"""Tests for PR 5D release asset generation, tag filtering, actionlint config, and release.yml."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from ft3_tools.__main__ import main as cli_main
from ft3_tools.catalog import CatalogError, StrictLoader, load_catalog
from ft3_tools.export import OUTPUTS, render_catalog
from ft3_tools.release import (
    ASSET_MAP,
    EXPECTED_RELEASE_FILES,
    _resolve_safe_out_dir,
    _validate_symlink_target_prefixes,
    build_release_assets,
    filter_published_stable_tags,
    format_prev_tag_output,
    parse_semver,
    run_release_filter,
)
from tests.helpers import ROOT, create_symlink_or_skip
from tests.test_catalog import (
    SAMPLE_UUID_1,
    SAMPLE_UUID_2,
    _commit_all,
    _git,
    _init_git_repo,
    _isolated_git_env,
    canonical_json,
    make_tactic,
    make_technique,
    write_fixture,
)


SHELL_AVAILABLE = sys.platform.startswith("linux") and all(
    shutil.which(t) for t in ("bash", "jq", "sha256sum")
)
REQUIRE_SHELL_TESTS = os.environ.get("FT3_REQUIRE_SHELL_TESTS") == "1"

EXPECTED_DOWNLOAD_ARTIFACT_SHA = "9000827ccba6bdab643e8b6fd33ac0654aef8333"  # v8.0.2 (>= v5.0.0)
EXPECTED_DEFAULT_SHELL = "bash --noprofile --norc -euo pipefail {0}"
EXPECTED_CONCURRENCY_GROUP = (
    "${{ github.event_name == 'push' && 'ft3-production-release' || "
    "format('ft3-release-dry-run-{0}', github.ref) }}"
)
REQUIRED_STEP_IDS = (
    "first-parent",
    "peel-tag",
    "validate-artifact-id",
    "download-artifact",
    "verify-artifacts",
    "publish-release",
)


def _load_strict_yaml(path: Path) -> dict:
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=StrictLoader)
    if not isinstance(data, dict):
        raise AssertionError(f"{path}: expected mapping")
    return data


def _extract_step_by_id(workflow: dict, job_name: str, step_id: str) -> dict:
    steps = workflow["jobs"][job_name]["steps"]
    for step in steps:
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"missing step id {step_id!r} in job {job_name!r}")


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _write_citation(repo: Path, version: str = "1.0.0", date_released: str | None = None) -> None:
    eff_date = _today_utc() if date_released is None else date_released
    content = (
        "cff-version: 1.2.0\n"
        'message: "Cite FT3"\n'
        'title: "FT3"\n'
        "type: dataset\n"
        f'version: "{version}"\n'
        f"date-released: {eff_date}\n"
    )
    (repo / "CITATION.cff").write_text(content, encoding="utf-8", newline="\n")


def _seed_release_repo(
    repo: Path,
    *,
    version: str = "1.0.0",
    date_released: str | None = None,
    techniques=None,
    registry=None,
) -> str:
    _init_git_repo(repo)
    kwargs = {"tactics": [make_tactic()], "techniques": techniques}
    if registry is not None:
        kwargs["registry"] = registry
    write_fixture(repo, **kwargs)
    rendered = render_catalog(load_catalog(repo))
    for name in OUTPUTS:
        (repo / name).write_bytes(rendered[name])
    _write_citation(repo, version=version, date_released=date_released)
    return _commit_all(repo, f"release {version}")


def _write_tags_file(path: Path, tags: list[str]) -> Path:
    path.write_bytes(canonical_json(tags))
    return path


def _shell_argv(shell_spec: str, script_path: Path) -> list[str]:
    parts = shlex.split(shell_spec)
    return [str(script_path) if p == "{0}" else p for p in parts]


class ReleaseUnitTests(unittest.TestCase):
    def test_semver_and_filter_published_stable_tags(self):
        self.assertEqual(
            parse_semver("v1.0.0"),
            ((1, "1"), (1, "0"), (1, "0")),
        )
        max18 = "9" * 18
        self.assertEqual(
            parse_semver(f"v0.{max18}.0"),
            ((1, "0"), (18, max18), (1, "0")),
        )
        self.assertLess(
            parse_semver("v1.0.9007199254740992"),
            parse_semver("v1.0.9007199254740993"),
        )
        for bad in (
            "1.0.0",
            "v01.0.0",
            "v1.00.0",
            "v1.0.00",
            f"v1.0.{'1' * 19}",
            "v1.0.0-alpha.1",
            "v1.0.0\n",
            "v1.0",
            123,
        ):
            with self.subTest(bad=bad), self.assertRaises(CatalogError):
                parse_semver(bad)

        self.assertEqual(format_prev_tag_output(None), "")
        self.assertEqual(format_prev_tag_output("v1.2.3"), "v1.2.3")

        pages = [
            [
                {"tag_name": "v2.0.0-rc.1", "draft": False, "prerelease": True},
                {"tag_name": "not-a-tag", "draft": True, "prerelease": False},
                {"tag_name": "v1.0.9007199254740993", "draft": False, "prerelease": False},
            ],
            [
                {"tag_name": "v1.0.9007199254740992", "draft": False, "prerelease": False},
                {"tag_name": "v1.0.9007199254740992", "draft": False, "prerelease": False},
            ],
        ]
        self.assertEqual(
            filter_published_stable_tags(pages),
            ["v1.0.9007199254740992", "v1.0.9007199254740993"],
        )

        # Malformed stable tag, non-bool flags, and bad shapes fail closed.
        for bad_pages in (
            {},
            [{}],
            [[{"tag_name": "v1.0.0", "draft": "false", "prerelease": False}]],
            [[{"tag_name": "v01.0.0", "draft": False, "prerelease": False}]],
        ):
            with self.subTest(bad_pages=bad_pages), self.assertRaises(CatalogError):
                filter_published_stable_tags(bad_pages)

        # CLI release-filter round-trip.
        with tempfile.TemporaryDirectory() as temp:
            inp = Path(temp) / "raw.json"
            out = Path(temp) / "tags.json"
            inp.write_bytes(canonical_json(pages))
            self.assertEqual(run_release_filter(inp, out), 0)
            self.assertEqual(
                out.read_bytes(),
                canonical_json(["v1.0.9007199254740992", "v1.0.9007199254740993"]),
            )
            self.assertEqual(cli_main(["release-filter", "--input", str(inp), "--output", str(out)]), 0)
            # Symlink output rejected.
            target = Path(temp) / "real.json"
            target.write_bytes(b"[]\n")
            link = Path(temp) / "link.json"
            create_symlink_or_skip(self, link, target)
            with self.assertRaises(CatalogError):
                run_release_filter(inp, link)

            # Write failure inside _atomic_write_file leaves zero .ft3-rel-* temp files.
            fail_out = Path(temp) / "fail-tags.json"
            with patch("ft3_tools.release._write_fd", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    run_release_filter(inp, fail_out)
            self.assertEqual(list(Path(temp).glob(".ft3-rel-*")), [])
            self.assertFalse(fail_out.exists())

            # Close-only failure after clean write/fsync also leaves zero .ft3-rel-* temp files.
            real_close = os.close
            real_open = os.open
            rel_fd: int | None = None

            def open_rel(path, flags, mode=0o777, *a, **kw):
                nonlocal rel_fd
                fd = real_open(path, flags, mode, *a, **kw)
                if ".ft3-rel-" in str(path):
                    rel_fd = fd
                return fd

            def close_rel_fail(fd):
                nonlocal rel_fd
                if rel_fd is not None and fd == rel_fd:
                    rel_fd = None
                    real_close(fd)
                    raise OSError("close fail")
                return real_close(fd)

            with (
                patch("ft3_tools.release.os.open", side_effect=open_rel),
                patch("ft3_tools.release.os.close", side_effect=close_rel_fail),
            ):
                with self.assertRaisesRegex(OSError, "close fail"):
                    run_release_filter(inp, fail_out)
            self.assertEqual(list(Path(temp).glob(".ft3-rel-*")), [])
            self.assertFalse(fail_out.exists())

    def test_golden_initial_and_subsequent_releases_and_monotonicity(self):
        with tempfile.TemporaryDirectory() as temp:
            base_dir = Path(temp)
            repo = base_dir / "repo"
            sha1 = _seed_release_repo(repo, version="1.0.0", date_released="2026-12-30")
            tags_file = _write_tags_file(base_dir / "tags.json", [])
            out1 = base_dir / "rel-1"

            # Verify --no-show-signature is passed to git show when reading commit_time_utc.
            real_run_git = subprocess.run
            seen_show_cmds: list[list[str]] = []

            def spy_run(cmd, *a, **kw):
                if isinstance(cmd, list) and "show" in cmd and "--format=%ct" in cmd:
                    seen_show_cmds.append(cmd)
                return real_run_git(cmd, *a, **kw)

            with patch("ft3_tools.catalog.subprocess.run", side_effect=spy_run), patch("sys.stdout", io.StringIO()):
                rc = cli_main([
                    "release-assets",
                    "--tag", "v1.0.0",
                    "--out-dir", str(out1),
                    "--published-tags", str(tags_file),
                    "--root", str(repo),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(any("--no-show-signature" in c for c in seen_show_cmds), seen_show_cmds)
            self.assertEqual({p.name for p in out1.iterdir()}, EXPECTED_RELEASE_FILES)

            manifest = json.loads((out1 / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["tag"], "v1.0.0")
            self.assertEqual(manifest["commit"], sha1)
            self.assertIsNone(manifest["previous_tag"])
            self.assertRegex(manifest["commit_time_utc"], r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
            self.assertEqual(
                manifest["counts"],
                {"tactics": 1, "techniques": 1, "retired_uuids": 0, "renumbered_ids": 0, "reference_exceptions": 0},
            )
            self.assertEqual([a["name"] for a in manifest["assets"]], [n for n, _ in ASSET_MAP])
            for asset in manifest["assets"]:
                blob = (out1 / asset["name"]).read_bytes()
                self.assertEqual(asset["bytes"], len(blob))
                self.assertEqual(asset["sha256"], hashlib.sha256(blob).hexdigest())
            self.assertEqual([a["name"] for a in manifest["interop_files"]], ["FT3_STIX.json"])
            for interop_asset in manifest["interop_files"]:
                blob = (out1 / interop_asset["name"]).read_bytes()
                self.assertEqual(interop_asset["bytes"], len(blob))
                self.assertEqual(interop_asset["sha256"], hashlib.sha256(blob).hexdigest())

            diff = json.loads((out1 / "diff.json").read_text(encoding="utf-8"))
            self.assertTrue(diff["initial_release"])
            self.assertIsNone(diff["base_ref"])
            self.assertIsNone(diff["base_commit"])
            self.assertEqual(len(diff["added"]), 1)

            sums = (out1 / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
            expected_hashed = sorted(EXPECTED_RELEASE_FILES - {"SHA256SUMS"})
            self.assertEqual([line.split("  ", 1)[1] for line in sums], expected_hashed)
            for line in sums:
                digest, fname = line.split("  ", 1)
                self.assertEqual(digest, hashlib.sha256((out1 / fname).read_bytes()).hexdigest())

            # Tag v1.0.0 and prepare v1.1.0 with column.ui=always enabled.
            sha1_ts = int(_git(repo, "show", "--no-show-signature", "-s", "--format=%ct", f"{sha1}^{{commit}}").strip())
            next_date = max(
                datetime.fromtimestamp(sha1_ts, tz=timezone.utc).date(),
                datetime.now(timezone.utc).date(),
            ).isoformat()
            _git(repo, "tag", "v1.0.0")
            _git(repo, "config", "column.ui", "always")
            _write_citation(repo, version="1.1.0", date_released=next_date)
            write_fixture(
                repo,
                tactics=[make_tactic()],
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT002", uuid=SAMPLE_UUID_2, name="Second"),
                ],
            )
            rendered = render_catalog(load_catalog(repo))
            for name in OUTPUTS:
                (repo / name).write_bytes(rendered[name])
            _commit_all(repo, "release 1.1.0")
            _write_tags_file(tags_file, ["v1.0.0"])

            out2 = base_dir / "rel-2"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    build_release_assets(repo, tag="v1.1.0", out_dir=out2, published_tags_path=tags_file),
                    0,
                )
            diff2 = json.loads((out2 / "diff.json").read_text(encoding="utf-8"))
            self.assertFalse(diff2["initial_release"])
            self.assertEqual(diff2["base_ref"], "v1.0.0")
            self.assertEqual(diff2["base_commit"], sha1)
            self.assertEqual([e["id"] for e in diff2["added"]], ["FT002"])

            # Non-monotonic tag rejected.
            out_bad = base_dir / "rel-bad"
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["release-assets", "--tag", "v1.0.0", "--out-dir", str(out_bad), "--published-tags", str(tags_file), "--root", str(repo)]),
                    1,
                )
            self.assertFalse(out_bad.exists())

            # Unreachable max_published tag rejected.
            _write_tags_file(tags_file, ["v1.0.5"])
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["release-assets", "--tag", "v1.1.0", "--out-dir", str(out_bad), "--published-tags", str(tags_file), "--root", str(repo)]),
                    1,
                )
            self.assertFalse(out_bad.exists())

            # Non-append-only predecessor registry fails before creating out_dir.
            _git(repo, "tag", "v1.1.0")
            (repo / "catalog/techniques/FT002.yaml").unlink()
            _write_citation(repo, version="1.2.0", date_released=next_date)
            write_fixture(
                repo,
                tactics=[make_tactic()],
                techniques=[make_technique(id="FT001", uuid=SAMPLE_UUID_1)],
                registry={
                    "schema_version": 1,
                    "retired": [{"id": "FT002", "uuid": SAMPLE_UUID_2, "status": "deprecated", "date": "02/01/2026", "reason": "Gone", "replaced_by": []}],
                    "renumbered_ids": [],
                },
            )
            rendered = render_catalog(load_catalog(repo))
            for name in OUTPUTS:
                (repo / name).write_bytes(rendered[name])
            _commit_all(repo, "retire FT002")
            _git(repo, "tag", "v1.2.0")

            # Tamper with retired entry in v1.3.0.
            write_fixture(
                repo,
                tactics=[make_tactic()],
                techniques=[make_technique(id="FT001", uuid=SAMPLE_UUID_1)],
                registry={
                    "schema_version": 1,
                    "retired": [],
                    "renumbered_ids": [],
                },
            )
            _write_citation(repo, version="1.3.0", date_released=next_date)
            _commit_all(repo, "tamper registry")
            _write_tags_file(tags_file, ["v1.0.0", "v1.1.0", "v1.2.0"])
            out_tamper = base_dir / "rel-tamper"
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["release-assets", "--tag", "v1.3.0", "--out-dir", str(out_tamper), "--published-tags", str(tags_file), "--root", str(repo)]),
                    1,
                )
            self.assertFalse(out_tamper.exists())

    def test_citation_strict_validation_prevents_out_dir_creation(self):
        with tempfile.TemporaryDirectory() as temp:
            base_dir = Path(temp)
            repo = base_dir / "repo"
            _seed_release_repo(repo, version="1.0.0", date_released="2026-12-30")
            tags_file = _write_tags_file(base_dir / "tags.json", [])

            for label, body in (
                ("empty", ""),
                ("list", "[]\n"),
                ("scalar", "abc\n"),
                ("bad_flow", "a: [unclosed\n"),
                ("tag_ts", 'version: "1.0.0"\ndate-released: !!timestamp 2025-7-8\n'),
                ("dup_key", 'version: "1.0.0"\nversion: "1.0.0"\ndate-released: 2026-12-30\n'),
                ("compact_date", 'version: "1.0.0"\ndate-released: "20250728"\n'),
                ("week_date", 'version: "1.0.0"\ndate-released: "2025-W31-1"\n'),
                ("datetime", 'version: "1.0.0"\ndate-released: 2026-12-30T00:00:00Z\n'),
                ("wrong_version", 'version: "9.9.9"\ndate-released: 2026-12-30\n'),
            ):
                with self.subTest(citation=label):
                    (repo / "CITATION.cff").write_text(body, encoding="utf-8", newline="\n")
                    _commit_all(repo, f"citation {label}")
                    out_dir = base_dir / f"out-{label}"
                    stderr = io.StringIO()
                    with patch("sys.stderr", stderr):
                        rc = cli_main([
                            "release-assets", "--tag", "v1.0.0",
                            "--out-dir", str(out_dir),
                            "--published-tags", str(tags_file),
                            "--root", str(repo),
                        ])
                    self.assertEqual(rc, 1, label)
                    self.assertIn("CITATION.cff", stderr.getvalue())
                    self.assertFalse(out_dir.exists())

            # Excessive nesting -> RecursionError translated to CatalogError (no out_dir created).
            (repo / "CITATION.cff").write_text(("[" * 2000) + ("]" * 2000) + "\n", encoding="utf-8", newline="\n")
            _commit_all(repo, "deep nesting")
            out_deep = base_dir / "out-deep"
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["release-assets", "--tag", "v1.0.0", "--out-dir", str(out_deep), "--published-tags", str(tags_file), "--root", str(repo)]),
                    1,
                )
            self.assertFalse(out_deep.exists())

            # date-released < prev_commit_date_utc rejected.
            _write_citation(repo, version="1.0.0", date_released="2026-12-30")
            _commit_all(repo, "good v1.0.0")
            _git(repo, "tag", "v1.0.0")
            head_ts = int(_git(repo, "show", "--no-show-signature", "-s", "--format=%ct", "v1.0.0^{commit}").strip())
            prev_day = datetime.fromtimestamp(head_ts - 86400, tz=timezone.utc).date().isoformat()
            _write_citation(repo, version="1.1.0", date_released=prev_day)
            _commit_all(repo, "old date")
            _write_tags_file(tags_file, ["v1.0.0"])
            out_old = base_dir / "out-old-date"
            err_old = io.StringIO()
            with patch("sys.stderr", err_old):
                self.assertEqual(
                    cli_main(["release-assets", "--tag", "v1.1.0", "--out-dir", str(out_old), "--published-tags", str(tags_file), "--root", str(repo)]),
                    1,
                )
            self.assertIn("precedes previous tag commit date", err_old.getvalue())
            self.assertFalse(out_old.exists())

    def test_dirty_tree_and_git_isolation_fixtures(self):
        with tempfile.TemporaryDirectory() as temp:
            base_dir = Path(temp)
            repo = base_dir / "repo"
            _seed_release_repo(repo, version="1.0.0", date_released="2026-12-30")
            tags_file = _write_tags_file(base_dir / "tags.json", [])

            def assert_fails_clean(label: str) -> None:
                out_dir = base_dir / f"dirty-{label}"
                with patch("sys.stderr", io.StringIO()):
                    rc = cli_main([
                        "release-assets", "--tag", "v1.0.0",
                        "--out-dir", str(out_dir),
                        "--published-tags", str(tags_file),
                        "--root", str(repo),
                    ])
                self.assertEqual(rc, 1, label)
                self.assertFalse(out_dir.exists(), label)

            # 1. YAML comment-only change.
            tpath = repo / "catalog/techniques/FT001.yaml"
            orig_t = tpath.read_bytes()
            tpath.write_bytes(orig_t + b"# comment\n")
            assert_fails_clean("yaml-comment")
            tpath.write_bytes(orig_t)

            # 2. Reordered exception objects.
            exc_path = repo / "catalog/reference-exceptions.json"
            orig_exc = exc_path.read_bytes()
            exc_path.write_text('{"findings": [], "schema_version": 1}\n', encoding="utf-8", newline="\n")
            assert_fails_clean("reordered-exc")
            exc_path.write_bytes(orig_exc)

            # 3. Staged source change.
            tpath.write_bytes(orig_t + b"# staged\n")
            _git(repo, "add", "catalog/techniques/FT001.yaml")
            assert_fails_clean("staged")
            _git(repo, "reset", "HEAD", "--", "catalog/techniques/FT001.yaml")
            tpath.write_bytes(orig_t)

            # 4. Locally regenerated-uncommitted artifact.
            art_path = repo / "FT3_Tactics.json"
            orig_art = art_path.read_bytes()
            art_path.write_bytes(orig_art + b"\n")
            assert_fails_clean("dirty-artifact")
            art_path.write_bytes(orig_art)

            # 5. Untracked file hidden by status.showUntrackedFiles=no.
            _git(repo, "config", "status.showUntrackedFiles", "no")
            stray = repo / "stray.txt"
            stray.write_text("hi\n", encoding="utf-8")
            assert_fails_clean("untracked-hidden")
            stray.unlink()
            _git(repo, "config", "--unset", "status.showUntrackedFiles")

            # 6a. Index-hidden YAML comment edit under assume-unchanged.
            _git(repo, "update-index", "--assume-unchanged", "catalog/techniques/FT001.yaml")
            tpath.write_bytes(orig_t + b"# assume-unchanged\n")
            assert_fails_clean("assume-unchanged")
            tpath.write_bytes(orig_t)
            _git(repo, "update-index", "--no-assume-unchanged", "catalog/techniques/FT001.yaml")

            # 6b. Index-hidden YAML comment edit under skip-worktree.
            _git(repo, "update-index", "--skip-worktree", "catalog/techniques/FT001.yaml")
            tpath.write_bytes(orig_t + b"# skip-worktree\n")
            assert_fails_clean("skip-worktree")
            tpath.write_bytes(orig_t)
            _git(repo, "update-index", "--no-skip-worktree", "catalog/techniques/FT001.yaml")

            # 7. Ignored .DS_Store under catalog/.
            gi = repo / ".gitignore"
            gi.write_text(".DS_Store\n", encoding="utf-8", newline="\n")
            _commit_all(repo, "ignore ds_store")
            ds = repo / "catalog/.DS_Store"
            ds.write_bytes(b"junk")
            assert_fails_clean("ignored-ds-store")
            ds.unlink()

            # 8. Tracked .DS_Store under catalog/.
            ds.write_bytes(b"junk")
            _git(repo, "add", "-f", "catalog/.DS_Store")
            _commit_all(repo, "tracked ds_store")
            assert_fails_clean("tracked-ds-store")
            _git(repo, "rm", "-f", "catalog/.DS_Store")
            _commit_all(repo, "remove ds_store")

            # Real $GIT_DIR/info/grafts fails closed with cwd != root.
            other = base_dir / "other"
            other.mkdir()
            grafts = repo / ".git/info/grafts"
            grafts.parent.mkdir(parents=True, exist_ok=True)
            head = _git(repo, "rev-parse", "HEAD").strip()
            grafts.write_text(f"{head}\n", encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(other)
                assert_fails_clean("info-grafts")
            finally:
                os.chdir(old_cwd)
            grafts.unlink()

            # refs/replace/* with distinct committer timestamp is neutralized via GIT_NO_REPLACE_OBJECTS=1.
            orig_ts = int(_git(repo, "show", "--no-show-signature", "-s", "--format=%ct", f"{head}^{{commit}}").strip())
            orig_utc = datetime.fromtimestamp(orig_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _git(repo, "tag", "v1.0.0")
            alt_env = {**_isolated_git_env(), "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"}
            alt = subprocess.run(
                ["git", "-c", "commit.gpgsign=false", "commit-tree", f"{head}^{{tree}}", "-m", "alt"],
                cwd=repo,
                env=alt_env,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            _git(repo, "replace", head, alt)
            out_rep = base_dir / "out-replace"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    build_release_assets(repo, tag="v1.0.0", out_dir=out_rep, published_tags_path=tags_file),
                    0,
                )
            manifest = json.loads((out_rep / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["commit"], head)
            self.assertEqual(manifest["commit_time_utc"], orig_utc)
            self.assertNotEqual(manifest["commit_time_utc"], "2020-01-01T00:00:00Z")

            # Unicode lookalike tag (v1.0.0 + U+00A0) on HEAD must not satisfy reachability for real v1.0.0 on side branch.
            _git(repo, "tag", "-d", "v1.0.0")
            _git(repo, "replace", "-d", head)
            _git(repo, "checkout", "-b", "unrelated")
            (repo / "unrelated.txt").write_text("x\n", encoding="utf-8")
            _commit_all(repo, "unrelated")
            _git(repo, "tag", "v1.0.0")
            _git(repo, "checkout", "master")
            _git(repo, "tag", "v1.0.0\u00a0")
            _write_tags_file(tags_file, ["v1.0.0"])
            _write_citation(repo, version="1.1.0")
            _commit_all(repo, "bump 1.1.0")
            out_nbsp = base_dir / "out-nbsp"
            with self.assertRaisesRegex(CatalogError, "not reachable"):
                build_release_assets(repo, tag="v1.1.0", out_dir=out_nbsp, published_tags_path=tags_file)
            self.assertFalse(out_nbsp.exists())

    def test_out_dir_safety_across_traversals_symlinks_and_races(self):
        with tempfile.TemporaryDirectory() as temp:
            base_dir = Path(temp)
            repo = base_dir / "repo"
            _seed_release_repo(repo, version="1.0.0", date_released="2026-12-30")
            external = base_dir / "external"
            external.mkdir()
            valid_dir = external / "valid_dir"
            valid_dir.mkdir()
            reg_file = external / "regular_file"
            reg_file.write_text("file\n", encoding="utf-8")

            # Reject equal/beneath repo root, trailing . / .., and empty.
            for bad in (
                "",
                str(repo),
                str(repo / "catalog/techniques/release"),
                f"{external}{os.sep}x{os.sep}.",
                f"{external}{os.sep}x{os.sep}..",
            ):
                with self.subTest(bad=bad), self.assertRaises(CatalogError):
                    _resolve_safe_out_dir(repo, bad)

            # Case-insensitive alias check (only when FS is case-insensitive).
            upper_repo = Path(str(repo).upper())
            try:
                ci_fs = os.path.samefile(upper_repo, repo)
            except OSError:
                ci_fs = False
            if ci_fs:
                with self.assertRaises(CatalogError):
                    _resolve_safe_out_dir(repo, upper_repo / "catalog/techniques/release")

            # Nonexistent intermediate + upward .. traversal resolves outside root without touching repo.
            safe_rel = _resolve_safe_out_dir(repo, repo / "catalog/techniques/absent/../../../../release-out")
            self.assertFalse((repo / "catalog/techniques/absent").exists())
            self.assertEqual(safe_rel.name, "release-out")

            # Non-empty existing dir rejected; final symlink rejected (including dangling).
            populated = external / "populated"
            populated.mkdir()
            (populated / "keep").write_text("x", encoding="utf-8")
            with self.assertRaises(CatalogError):
                _resolve_safe_out_dir(repo, populated)

            final_link = external / "final_link"
            create_symlink_or_skip(self, final_link, external / "missing_target")
            with self.assertRaises(CatalogError):
                _resolve_safe_out_dir(repo, final_link)
            with self.assertRaises(CatalogError):
                _resolve_safe_out_dir(repo, external / "missing/../final_link")

            # Ancestor symlink loop, dangling symlink, regular-file, and alias->regular/missing patterns.
            loop_a = external / "loop_a"
            loop_b = external / "loop_b"
            create_symlink_or_skip(self, loop_a, loop_b)
            create_symlink_or_skip(self, loop_b, loop_a)
            dangling = external / "dangling"
            create_symlink_or_skip(self, dangling, external / "nope")
            # Use relative targets so Windows stores '..' verbatim (CreateSymbolicLinkW collapses absolute targets at creation time).
            alias_reg = external / "alias_reg"
            create_symlink_or_skip(self, alias_reg, Path("regular_file") / ".." / "valid_dir")
            alias_miss = external / "alias_miss"
            create_symlink_or_skip(self, alias_miss, Path("missing") / ".." / "valid_dir")
            alias_chain = external / "alias_chain"
            create_symlink_or_skip(self, alias_chain, Path("alias_reg"))
            link_to_reg = external / "link_to_reg"
            create_symlink_or_skip(self, link_to_reg, reg_file)
            repo_link = external / "repo_link"
            create_symlink_or_skip(self, repo_link, repo)

            for bad in (
                external / "loop_a/../release",
                external / "missing/../loop_a/../release",
                external / "dangling/../release",
                external / "missing/../dangling/../release",
                external / "regular_file/../release",
                link_to_reg / "release",
                alias_reg / "release",
                alias_miss / "release",
                alias_chain / "release",
                repo_link / "catalog/release",
            ):
                with self.subTest(bad=str(bad)), self.assertRaises(CatalogError):
                    _resolve_safe_out_dir(repo, bad)

            # Concurrent-removal race: Path.stat raises FileNotFoundError after resolve(strict=True).
            real_stat = Path.stat
            raced = False

            def race_stat(self_path, *a, **kw):
                nonlocal raced
                if not raced and self_path.name == "valid_dir":
                    raced = True
                    raise FileNotFoundError(2, "No such file", str(self_path))
                return real_stat(self_path, *a, **kw)

            with patch.object(Path, "stat", race_stat):
                with self.assertRaises(CatalogError):
                    _resolve_safe_out_dir(repo, valid_dir / "release")
            self.assertTrue(raced)

            # Multi-level missing output directory creates all intermediate dirs and writes 9 assets.
            tags_file = _write_tags_file(base_dir / "tags.json", [])
            nested_out = external / "a" / "b" / "c"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    build_release_assets(repo, tag="v1.0.0", out_dir=nested_out, published_tags_path=tags_file),
                    0,
                )
            self.assertEqual({p.name for p in nested_out.iterdir()}, EXPECTED_RELEASE_FILES)

            # Ancestor replaced with a symlink after validation fails closed in _write_release_outputs_safely.
            from ft3_tools.release import _write_release_outputs_safely
            swapped = external / "swapped_parent"
            swapped.mkdir()
            target_dir = external / "target_dir"
            target_dir.mkdir()
            cand = _resolve_safe_out_dir(repo, swapped / "child" / "rel")
            swapped.rmdir()
            create_symlink_or_skip(self, swapped, target_dir)
            with self.assertRaises(CatalogError):
                _write_release_outputs_safely(cand, {"FT3_Tactics.json": b"{}"})
            self.assertEqual(list(target_dir.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows path validation")
    def test_windows_anchored_and_embedded_drive_out_dir(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            _seed_release_repo(repo)
            for bad in (
                r"D:artifacts\release",
                r"\artifacts\release",
                r"sub\D:release",
                r"sub\D:tmp\release",
                r"C:\external\D:release",
            ):
                with self.subTest(bad=bad), self.assertRaises(CatalogError):
                    _resolve_safe_out_dir(repo, bad)

    def test_validate_symlink_target_prefixes_extended_and_depth(self):
        def _fake_stat(mode: int) -> SimpleNamespace:
            return SimpleNamespace(st_mode=mode)

        def _make_win_harness(entries: dict[str, int], links: dict[str, str]):
            lstat_calls: list[str] = []

            class _MockWinPath(PureWindowsPath):
                def stat(self):
                    key = str(self)
                    if key not in entries:
                        raise FileNotFoundError(2, "No such file", key)
                    return _fake_stat(entries[key])

            def fake_lstat(path):
                key = str(path)
                lstat_calls.append(key)
                if key not in entries:
                    raise FileNotFoundError(2, "No such file", key)
                return _fake_stat(entries[key])

            def fake_readlink(path):
                return links[str(path)]

            return _MockWinPath, fake_lstat, fake_readlink, lstat_calls

        # 1. \\?\UNC\ and lowercase \\?\unc\ extended prefixes
        for prefix in (r"\\?\UNC", r"\\?\unc"):
            with self.subTest(unc_prefix=prefix):
                root_link = r"C:\ext\link"
                ok_entries = {
                    root_link: stat.S_IFLNK,
                    "\\\\server\\share\\": stat.S_IFDIR,
                    r"\\server\share\dir": stat.S_IFDIR,
                    r"\\server\share": stat.S_IFDIR,
                    r"\\server\share\ok": stat.S_IFDIR,
                }
                ok_links = {root_link: rf"{prefix}\server\share\dir\..\ok"}
                MockP, flstat, freadlink, _ = _make_win_harness(ok_entries, ok_links)
                with (
                    patch("ft3_tools.release.Path", MockP),
                    patch("ft3_tools.release.os.lstat", flstat),
                    patch("ft3_tools.release.os.readlink", freadlink),
                ):
                    _validate_symlink_target_prefixes(MockP(root_link))

                for bad_mode_name, bad_entries in (
                    ("missing", {k: v for k, v in ok_entries.items() if k != r"\\server\share\dir"}),
                    ("regular", {**ok_entries, r"\\server\share\dir": stat.S_IFREG}),
                ):
                    with self.subTest(unc_prefix=prefix, bad=bad_mode_name):
                        MockP, flstat, freadlink, _ = _make_win_harness(bad_entries, ok_links)
                        with (
                            patch("ft3_tools.release.Path", MockP),
                            patch("ft3_tools.release.os.lstat", flstat),
                            patch("ft3_tools.release.os.readlink", freadlink),
                            self.assertRaises(CatalogError),
                        ):
                            _validate_symlink_target_prefixes(MockP(root_link))

        # 2. \\?\<drive>: extended prefix stripped cleanly
        root_link = r"C:\ext\drive_link"
        drive_entries = {
            root_link: stat.S_IFLNK,
            r"C:\ext": stat.S_IFDIR,
            r"C:\ext\dir": stat.S_IFDIR,
            r"C:\ext\ok": stat.S_IFDIR,
        }
        drive_links = {root_link: r"\\?\C:\ext\dir\..\ok"}
        MockP, flstat, freadlink, _ = _make_win_harness(drive_entries, drive_links)
        with (
            patch("ft3_tools.release.Path", MockP),
            patch("ft3_tools.release.os.lstat", flstat),
            patch("ft3_tools.release.os.readlink", freadlink),
        ):
            _validate_symlink_target_prefixes(MockP(root_link))
        for bad_name, bad_entries in (
            ("missing", {k: v for k, v in drive_entries.items() if k != r"C:\ext\dir"}),
            ("regular", {**drive_entries, r"C:\ext\dir": stat.S_IFREG}),
        ):
            with self.subTest(drive_bad=bad_name):
                MockP, flstat, freadlink, _ = _make_win_harness(bad_entries, drive_links)
                with (
                    patch("ft3_tools.release.Path", MockP),
                    patch("ft3_tools.release.os.lstat", flstat),
                    patch("ft3_tools.release.os.readlink", freadlink),
                    self.assertRaises(CatalogError),
                ):
                    _validate_symlink_target_prefixes(MockP(root_link))

        # 3. \\?\Volume{GUID}\ prefix preserved verbatim
        vol = r"\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}"
        vol_link = r"C:\ext\vol_link"
        vol_entries = {
            vol_link: stat.S_IFLNK,
            f"{vol}\\": stat.S_IFDIR,
            rf"{vol}\dir": stat.S_IFDIR,
            rf"{vol}\ok": stat.S_IFDIR,
        }
        vol_links = {vol_link: rf"{vol}\dir\..\ok"}
        MockP, flstat, freadlink, calls = _make_win_harness(vol_entries, vol_links)
        with (
            patch("ft3_tools.release.Path", MockP),
            patch("ft3_tools.release.os.lstat", flstat),
            patch("ft3_tools.release.os.readlink", freadlink),
        ):
            _validate_symlink_target_prefixes(MockP(vol_link))
        self.assertTrue(any(c.startswith(vol) for c in calls), f"Volume prefix stripped in {calls}")
        for bad_name, bad_entries in (
            ("missing", {k: v for k, v in vol_entries.items() if k != rf"{vol}\dir"}),
            ("regular", {**vol_entries, rf"{vol}\dir": stat.S_IFREG}),
        ):
            with self.subTest(vol_bad=bad_name):
                MockP, flstat, freadlink, _ = _make_win_harness(bad_entries, vol_links)
                with (
                    patch("ft3_tools.release.Path", MockP),
                    patch("ft3_tools.release.os.lstat", flstat),
                    patch("ft3_tools.release.os.readlink", freadlink),
                    self.assertRaises(CatalogError),
                ):
                    _validate_symlink_target_prefixes(MockP(vol_link))

        # 4. max_depth counts symlink hops only (depth-21 chain rejected; 25 plain dirs accepted)
        chain_entries = {rf"C:\c\l{i}": stat.S_IFLNK for i in range(22)}
        chain_entries[r"C:\c"] = stat.S_IFDIR
        chain_entries[r"C:\c\end"] = stat.S_IFDIR
        chain_links = {rf"C:\c\l{i}": rf"C:\c\l{i + 1}" for i in range(21)}
        chain_links[r"C:\c\l21"] = r"C:\c\end"
        MockP, flstat, freadlink, _ = _make_win_harness(chain_entries, chain_links)
        with (
            patch("ft3_tools.release.Path", MockP),
            patch("ft3_tools.release.os.lstat", flstat),
            patch("ft3_tools.release.os.readlink", freadlink),
            self.assertRaisesRegex(CatalogError, "exceeded max depth"),
        ):
            _validate_symlink_target_prefixes(MockP(r"C:\c\l0"))

        deep_entries = {r"C:\ext\deep_link": stat.S_IFLNK}
        cur = r"C:\d"
        deep_entries[cur] = stat.S_IFDIR
        for i in range(25):
            cur = rf"{cur}\s{i}"
            deep_entries[cur] = stat.S_IFDIR
        MockP, flstat, freadlink, _ = _make_win_harness(deep_entries, {r"C:\ext\deep_link": cur})
        with (
            patch("ft3_tools.release.Path", MockP),
            patch("ft3_tools.release.os.lstat", flstat),
            patch("ft3_tools.release.os.readlink", freadlink),
        ):
            _validate_symlink_target_prefixes(MockP(r"C:\ext\deep_link"))


class ReleaseWorkflowStructureTests(unittest.TestCase):
    def test_release_workflow_and_actionlint_structure(self):
        wf_path = ROOT / ".github/workflows/release.yml"
        al_path = ROOT / ".github/actionlint.yaml"
        wf = _load_strict_yaml(wf_path)
        al = _load_strict_yaml(al_path)

        # Quoted 'on': key parsed as string.
        self.assertIn("on", wf)
        self.assertEqual(wf["on"]["push"]["tags"], ["v[0-9]*.[0-9]*.[0-9]*"])
        self.assertIn("version", wf["on"]["workflow_dispatch"]["inputs"])
        self.assertEqual(wf["defaults"]["run"]["shell"], EXPECTED_DEFAULT_SHELL)

        # Exact concurrency contract.
        conc = wf["concurrency"]
        self.assertEqual(set(conc), {"group", "cancel-in-progress", "queue"})
        self.assertIs(conc["cancel-in-progress"], False)
        self.assertEqual(conc["queue"], "max")
        self.assertEqual(conc["group"], EXPECTED_CONCURRENCY_GROUP)

        # Zero ${{ inside any run: script body across all jobs.
        for job_name, job in wf["jobs"].items():
            for step in job["steps"]:
                if "run" in step:
                    self.assertNotIn("${{", step["run"], f"{job_name}/{step.get('id') or step.get('name')}")

        # Required step IDs present.
        _extract_step_by_id(wf, "build", "first-parent")
        _extract_step_by_id(wf, "build", "peel-tag")
        val_step = _extract_step_by_id(wf, "publish", "validate-artifact-id")
        dl_step = _extract_step_by_id(wf, "publish", "download-artifact")
        _extract_step_by_id(wf, "publish", "verify-artifacts")
        _extract_step_by_id(wf, "publish", "publish-release")

        # validate-artifact-id strictly precedes download-artifact with matching artifact ID expr.
        pub_steps = wf["jobs"]["publish"]["steps"]
        self.assertLess(pub_steps.index(val_step), pub_steps.index(dl_step))
        self.assertEqual(val_step["env"]["ARTIFACT_ID"], dl_step["with"]["artifact-ids"])
        self.assertEqual(dl_step["uses"], f"actions/download-artifact@{EXPECTED_DOWNLOAD_ARTIFACT_SHA}")
        self.assertIs(dl_step["with"]["merge-multiple"], True)
        self.assertNotIn("name", dl_step["with"])

        # actionlint.yaml ignores only the exact v1.7.12 queue diagnostic.
        ignores = al["paths"][".github/workflows/release.yml"]["ignore"]
        self.assertEqual(len(ignores), 1)
        pat = re.compile(ignores[0])
        self.assertIsNotNone(
            pat.search('unexpected key "queue" for "concurrency" section. expected one of "cancel-in-progress", "group"')
        )
        self.assertIsNone(
            pat.search('unexpected key "bogus" for "concurrency" section. expected one of "cancel-in-progress", "group"')
        )

    def test_require_shell_tests_env_meta(self):
        # Subprocess meta-test: when FT3_REQUIRE_SHELL_TESTS=1 and tools are missing, test fails.
        env_fail = {**os.environ, "FT3_REQUIRE_SHELL_TESTS": "1", "PATH": ""}
        proc_fail = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_release.ReleaseWorkflowShellTests.test_job1_first_parent_and_sigpipe"],
            cwd=ROOT,
            env=env_fail,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn("FT3_REQUIRE_SHELL_TESTS=1", proc_fail.stdout + proc_fail.stderr)

        # When unset on non-Linux (or missing tools), it skips cleanly.
        if not SHELL_AVAILABLE:
            env_skip = {k: v for k, v in os.environ.items() if k != "FT3_REQUIRE_SHELL_TESTS"}
            proc_skip = subprocess.run(
                [sys.executable, "-m", "unittest", "tests.test_release.ReleaseWorkflowShellTests.test_job1_first_parent_and_sigpipe"],
                cwd=ROOT,
                env=env_skip,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_skip.returncode, 0, proc_skip.stderr)
            self.assertIn("skipped", proc_skip.stderr)


@unittest.skipUnless(REQUIRE_SHELL_TESTS or SHELL_AVAILABLE, "requires Linux with bash, jq, and sha256sum")
class ReleaseWorkflowShellTests(unittest.TestCase):
    def setUp(self) -> None:
        if not SHELL_AVAILABLE:
            self.fail("FT3_REQUIRE_SHELL_TESTS=1 but required shell test dependencies are missing")
        self.wf = _load_strict_yaml(ROOT / ".github/workflows/release.yml")
        self.shell_spec = self.wf["defaults"]["run"]["shell"]

    def _run_step(self, job: str, step_id: str, *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
        script = _extract_step_by_id(self.wf, job, step_id)["run"]
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8", newline="\n") as fh:
            fh.write(script)
            script_path = Path(fh.name)
        try:
            return subprocess.run(
                _shell_argv(self.shell_spec, script_path),
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            script_path.unlink(missing_ok=True)

    def _write_mock_gh(self, bin_dir: Path, body: str) -> None:
        gh_path = bin_dir / "gh"
        gh_path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8", newline="\n")
        gh_path.chmod(0o755)

    def test_job1_first_parent_and_sigpipe(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            repo = base / "repo"
            _init_git_repo(repo)
            (repo / "f.txt").write_text("1\n", encoding="utf-8")
            c1 = _commit_all(repo, "c1")
            _git(repo, "checkout", "-b", "side")
            (repo / "f.txt").write_text("side\n", encoding="utf-8")
            c_side = _commit_all(repo, "side")
            _git(repo, "checkout", "master")
            _git(repo, "merge", "--no-ff", "side", "-m", "merge side")
            c_merge = _git(repo, "rev-parse", "HEAD").strip()
            _git(repo, "update-ref", "refs/remotes/origin/master", c_merge)

            env = _isolated_git_env()
            # Merge tip passes first-parent check.
            res_ok = self._run_step("build", "first-parent", env={**env, "EXPECTED_COMMIT": c_merge}, cwd=repo)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            # Side-branch commit passes ancestry but fails first-parent check.
            _git(repo, "checkout", "--detach", c_side)
            res_side = self._run_step("build", "first-parent", env={**env, "EXPECTED_COMMIT": c_side}, cwd=repo)
            self.assertNotEqual(res_side.returncode, 0)
            self.assertIn("first-parent", res_side.stderr)

            # >64 KiB synthetic SHA stream with HEAD at tip proves zero SIGPIPE under pipefail.
            mock_bin = base / "bin"
            mock_bin.mkdir()
            git_mock = mock_bin / "git"
            git_mock.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"$*\" == *\"rev-list --first-parent\"* ]]; then\n"
                f"  printf '%s\\n' '{c1}'\n"
                "  for _ in $(seq 1 2000); do printf '0123456789abcdef0123456789abcdef01234567\\n'; done\n"
                "  exit 0\n"
                "fi\n"
                "if [[ \"$*\" == *\"rev-parse --verify\"* ]]; then\n"
                f"  printf '%s\\n' '{c1}'\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
                newline="\n",
            )
            git_mock.chmod(0o755)
            res_pipe = self._run_step(
                "build", "first-parent",
                env={**env, "PATH": f"{mock_bin}:{os.environ['PATH']}", "EXPECTED_COMMIT": c1},
                cwd=repo,
            )
            self.assertEqual(res_pipe.returncode, 0, res_pipe.stderr)

    def test_job1_peel_tag_mock_gh(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            bin_dir = base / "bin"
            bin_dir.mkdir()
            commit_sha = "a" * 40
            tag_a = "b" * 40
            tag_b = "c" * 40

            for case, script_body, expected_sha, expect_ok in (
                (
                    "lightweight",
                    f'echo \'{{"object":{{"type":"commit","sha":"{commit_sha}"}}}}\'\n',
                    commit_sha,
                    True,
                ),
                (
                    "nested-annotated",
                    f'case "$2" in\n'
                    f'  */git/ref/tags/*) echo \'{{"object":{{"type":"tag","sha":"{tag_a}"}}}}\' ;;\n'
                    f'  */git/tags/{tag_a}) echo \'{{"object":{{"type":"tag","sha":"{tag_b}"}}}}\' ;;\n'
                    f'  */git/tags/{tag_b}) echo \'{{"object":{{"type":"commit","sha":"{commit_sha}"}}}}\' ;;\n'
                    f'  *) exit 1 ;;\n'
                    f'esac\n',
                    commit_sha,
                    True,
                ),
                (
                    "moved",
                    f'echo \'{{"object":{{"type":"commit","sha":"{"d" * 40}"}}}}\'\n',
                    commit_sha,
                    False,
                ),
                (
                    "deleted",
                    'exit 1\n',
                    commit_sha,
                    False,
                ),
                (
                    "non-commit",
                    f'echo \'{{"object":{{"type":"tree","sha":"{commit_sha}"}}}}\'\n',
                    commit_sha,
                    False,
                ),
            ):
                with self.subTest(case=case):
                    self._write_mock_gh(bin_dir, script_body)
                    res = self._run_step(
                        "build", "peel-tag",
                        env={
                            "PATH": f"{bin_dir}:{os.environ['PATH']}",
                            "GH_TOKEN": "tok",
                            "GH_REPO": "org/repo",
                            "TAG": "v1.0.0",
                            "EXPECTED_COMMIT": expected_sha,
                        },
                        cwd=base,
                    )
                    if expect_ok:
                        self.assertEqual(res.returncode, 0, res.stderr)
                    else:
                        self.assertNotEqual(res.returncode, 0)

    def test_job2_validate_verify_and_publish_mock_gh(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            repo = base / "repo"
            sha1 = _seed_release_repo(repo, version="1.0.0", date_released="2026-12-30")
            tags_file = _write_tags_file(base / "tags.json", [])
            rel_dir = base / "rel"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    build_release_assets(repo, tag="v1.0.0", out_dir=rel_dir, published_tags_path=tags_file),
                    0,
                )
            sums_sha = hashlib.sha256((rel_dir / "SHA256SUMS").read_bytes()).hexdigest()

            # validate-artifact-id
            for aid, ok in (("123456", True), ("", False), ("12ab", False), ("12 34", False)):
                res = self._run_step(
                    "publish", "validate-artifact-id",
                    env={"PATH": os.environ["PATH"], "ARTIFACT_ID": aid},
                    cwd=base,
                )
                self.assertEqual(res.returncode == 0, ok, aid)

            # verify-artifacts (good initial release)
            base_ver_env = {
                "PATH": os.environ["PATH"],
                "RELEASE_DIR": str(rel_dir),
                "EXPECTED_TAG": "v1.0.0",
                "EXPECTED_PREV_TAG": "",
                "EXPECTED_PREV_COMMIT": "",
                "EXPECTED_COMMIT": sha1,
                "EXPECTED_SHA256SUMS": sums_sha,
            }
            res_ok = self._run_step("publish", "verify-artifacts", env=base_ver_env, cwd=base)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

            # Mismatched metadata (even with internally valid checksums!) rejected.
            def _rehash(directory: Path) -> str:
                entries = [
                    f"{hashlib.sha256((directory / fname).read_bytes()).hexdigest()}  {fname}\n"
                    for fname in sorted(EXPECTED_RELEASE_FILES - {"SHA256SUMS"})
                ]
                (directory / "SHA256SUMS").write_text("".join(entries), encoding="utf-8", newline="\n")
                return hashlib.sha256((directory / "SHA256SUMS").read_bytes()).hexdigest()

            bad_rel = base / "bad-rel"
            shutil.copytree(rel_dir, bad_rel)
            d = json.loads((bad_rel / "diff.json").read_text(encoding="utf-8"))
            d["base_ref"] = ""  # must be JSON null on initial release!
            (bad_rel / "diff.json").write_bytes(canonical_json(d))
            res_bad = self._run_step(
                "publish", "verify-artifacts",
                env={**base_ver_env, "RELEASE_DIR": str(bad_rel), "EXPECTED_SHA256SUMS": _rehash(bad_rel)},
                cwd=base,
            )
            self.assertNotEqual(res_bad.returncode, 0)

            # Missing mandatory null keys (previous_tag / base_ref / base_commit) rejected.
            for fname, key in (("manifest.json", "previous_tag"), ("diff.json", "base_ref"), ("diff.json", "base_commit")):
                with self.subTest(missing_key=f"{fname}:{key}"):
                    miss_dir = base / f"miss-{fname}-{key}"
                    shutil.copytree(rel_dir, miss_dir)
                    obj = json.loads((miss_dir / fname).read_text(encoding="utf-8"))
                    del obj[key]
                    (miss_dir / fname).write_bytes(canonical_json(obj))
                    res_miss = self._run_step(
                        "publish", "verify-artifacts",
                        env={**base_ver_env, "RELEASE_DIR": str(miss_dir), "EXPECTED_SHA256SUMS": _rehash(miss_dir)},
                        cwd=base,
                    )
                    self.assertNotEqual(res_miss.returncode, 0)

            # Concatenated JSON documents rejected for both manifest.json and diff.json.
            for fname in ("manifest.json", "diff.json"):
                with self.subTest(concat_json=fname):
                    cat_dir = base / f"concat-{fname}"
                    shutil.copytree(rel_dir, cat_dir)
                    valid_bytes = (cat_dir / fname).read_bytes()
                    (cat_dir / fname).write_bytes(b"{}\n" + valid_bytes)
                    res_cat = self._run_step(
                        "publish", "verify-artifacts",
                        env={**base_ver_env, "RELEASE_DIR": str(cat_dir), "EXPECTED_SHA256SUMS": _rehash(cat_dir)},
                        cwd=base,
                    )
                    self.assertNotEqual(res_cat.returncode, 0)

            # Unterminated final 9th line in SHA256SUMS rejected.
            unterm_dir = base / "unterm-rel"
            shutil.copytree(rel_dir, unterm_dir)
            orig_sums = (unterm_dir / "SHA256SUMS").read_text(encoding="utf-8")
            (unterm_dir / "SHA256SUMS").write_text(orig_sums + ("0" * 64) + "  extra.json", encoding="utf-8", newline="\n")
            unterm_sha = hashlib.sha256((unterm_dir / "SHA256SUMS").read_bytes()).hexdigest()
            res_unterm = self._run_step(
                "publish", "verify-artifacts",
                env={**base_ver_env, "RELEASE_DIR": str(unterm_dir), "EXPECTED_SHA256SUMS": unterm_sha},
                cwd=base,
            )
            self.assertNotEqual(res_unterm.returncode, 0)

            # Extra file, symlink entry, and SHA256SUMS digest mismatch rejected.
            extra_dir = base / "extra-rel"
            shutil.copytree(rel_dir, extra_dir)
            (extra_dir / "extra.txt").write_text("x", encoding="utf-8")
            self.assertNotEqual(self._run_step("publish", "verify-artifacts", env={**base_ver_env, "RELEASE_DIR": str(extra_dir)}, cwd=base).returncode, 0)

            sym_dir = base / "sym-rel"
            shutil.copytree(rel_dir, sym_dir)
            (sym_dir / "diff.json").unlink()
            (sym_dir / "diff.json").symlink_to(rel_dir / "diff.json")
            self.assertNotEqual(self._run_step("publish", "verify-artifacts", env={**base_ver_env, "RELEASE_DIR": str(sym_dir)}, cwd=base).returncode, 0)

            self.assertNotEqual(self._run_step("publish", "verify-artifacts", env={**base_ver_env, "EXPECTED_SHA256SUMS": "0" * 64}, cwd=base).returncode, 0)

            # Inverted diff.initial_release (with valid recomputed checksums) rejected on initial release.
            inv_init_dir = base / "inv-init-rel"
            shutil.copytree(rel_dir, inv_init_dir)
            d_inv = json.loads((inv_init_dir / "diff.json").read_text(encoding="utf-8"))
            d_inv["initial_release"] = False
            (inv_init_dir / "diff.json").write_bytes(canonical_json(d_inv))
            res_inv_init = self._run_step(
                "publish", "verify-artifacts",
                env={**base_ver_env, "RELEASE_DIR": str(inv_init_dir), "EXPECTED_SHA256SUMS": _rehash(inv_init_dir)},
                cwd=base,
            )
            self.assertNotEqual(res_inv_init.returncode, 0)

            # Non-initial release passes verify-artifacts.
            _git(repo, "tag", "v1.0.0")
            _write_citation(repo, version="1.1.0")
            sha2 = _commit_all(repo, "v1.1.0")
            _write_tags_file(tags_file, ["v1.0.0"])
            rel2_dir = base / "rel-2"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(build_release_assets(repo, tag="v1.1.0", out_dir=rel2_dir, published_tags_path=tags_file), 0)
            sums2_sha = hashlib.sha256((rel2_dir / "SHA256SUMS").read_bytes()).hexdigest()
            v2_env = {
                "PATH": os.environ["PATH"],
                "RELEASE_DIR": str(rel2_dir),
                "EXPECTED_TAG": "v1.1.0",
                "EXPECTED_PREV_TAG": "v1.0.0",
                "EXPECTED_PREV_COMMIT": sha1,
                "EXPECTED_COMMIT": sha2,
                "EXPECTED_SHA256SUMS": sums2_sha,
            }
            res_v2 = self._run_step("publish", "verify-artifacts", env=v2_env, cwd=base)
            self.assertEqual(res_v2.returncode, 0, res_v2.stderr)

            # Inverted diff.initial_release (with valid recomputed checksums) rejected on non-initial release.
            inv_v2_dir = base / "inv-v2-rel"
            shutil.copytree(rel2_dir, inv_v2_dir)
            d2_inv = json.loads((inv_v2_dir / "diff.json").read_text(encoding="utf-8"))
            d2_inv["initial_release"] = True
            (inv_v2_dir / "diff.json").write_bytes(canonical_json(d2_inv))
            res_inv_v2 = self._run_step(
                "publish", "verify-artifacts",
                env={**v2_env, "RELEASE_DIR": str(inv_v2_dir), "EXPECTED_SHA256SUMS": _rehash(inv_v2_dir)},
                cwd=base,
            )
            self.assertNotEqual(res_inv_v2.returncode, 0)

            # publish-release mock-gh scenarios: log every `gh release create` call, assert exact args on success
            # and zero create calls + expected diagnostic on every negative case.
            bin_dir = base / "bin"
            bin_dir.mkdir()
            create_log = base / "create.log"
            expected_assets = [str(rel_dir / n) for n in sorted(EXPECTED_RELEASE_FILES)]
            big_body_cmd = (
                "printf 'HTTP/2.0 200 OK\\r\\n\\r\\n'; "
                "python3 -c 'import sys; sys.stdout.write(\"x\" * 200000)'"
            )
            for case, mock_script, tag, prev_tag, prev_commit, expect_ok, err_substr in (
                (
                    "initial-404-ok",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; echo CREATED; exit 0; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo "[[]]"; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", True, "",
                ),
                (
                    "http-200-exists",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 200 OK\\r\\n\\r\\n"; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "Published release already exists",
                ),
                (
                    "http-200-large-no-sigpipe",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then {big_body_cmd}; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "Published release already exists",
                ),
                (
                    "http-404-rc0-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "Unexpected zero exit status on HTTP 404",
                ),
                (
                    "http-403",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 403 Forbidden\\r\\n\\r\\n"; echo "rate limited" >&2; exit 1; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "rate limited",
                ),
                (
                    "http-500",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 500 Internal Error\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "500 Internal Error",
                ),
                (
                    "transport-error-no-http-status",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then echo "dial tcp: lookup api.github.com: no such host" >&2; exit 1; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "Unexpected HTTP response",
                ),
                (
                    "malformed-pagination-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0"}}]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "invalid releases payload",
                ),
                (
                    "draft-collision",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":true,"prerelease":false,"tag_name":"v1.0.0"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.0", "", "", False, "draft release already exists for tag",
                ),
                (
                    "jq-trailing-newline-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0\\n"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.1.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "malformed stable tag",
                ),
                (
                    "jq-embedded-newline-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0\\nv1.0.1"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.1.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "malformed stable tag",
                ),
                (
                    "jq-19-digit-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.{"1" * 19}"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v2.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v2.0.0", f"v1.0.{'1' * 19}", sha1, False, "malformed stable tag",
                ),
                (
                    "concurrent-higher-release-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0"}},{{"draft":false,"prerelease":false,"tag_name":"v1.2.0"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.1.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "published stable releases changed since build",
                ),
                (
                    "concurrent-predecessor-drift-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.5"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.1.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "published stable releases changed since build",
                ),
                (
                    "prev-tag-moved-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.1.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/v1.0.0"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{"f" * 40}"}}}}\'; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "Previous tag v1.0.0 moved",
                ),
                (
                    "large-component-ok",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; echo CREATED; exit 0; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.9007199254740992"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/compare/"* ]]; then echo "ahead"; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.0.9007199254740993", "v1.0.9007199254740992", sha1, True, "",
                ),
                (
                    "compare-diverged-rejected",
                    f'if [[ "$1" == "release" ]]; then printf \'%s\\n\' "$@" > "$CREATE_LOG"; exit 99; fi\n'
                    f'if [[ "$*" == *"--include"*"/releases/tags/"* ]]; then printf "HTTP/2.0 404 Not Found\\r\\n\\r\\n"; exit 1; fi\n'
                    f'if [[ "$*" == *"--paginate"* ]]; then echo \'[[{{"draft":false,"prerelease":false,"tag_name":"v1.0.0"}}]]\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/git/ref/tags/"* ]]; then echo \'{{"object":{{"type":"commit","sha":"{sha1}"}}}}\'; exit 0; fi\n'
                    f'if [[ "$*" == *"/compare/"* ]]; then echo "diverged"; exit 0; fi\n'
                    f'exit 1\n',
                    "v1.1.0", "v1.0.0", sha1, False, "not ahead/identical",
                ),
            ):
                with self.subTest(case=case):
                    create_log.unlink(missing_ok=True)
                    self._write_mock_gh(bin_dir, mock_script)
                    res = self._run_step(
                        "publish", "publish-release",
                        env={
                            "PATH": f"{bin_dir}:{os.environ['PATH']}",
                            "GH_TOKEN": "tok",
                            "GH_REPO": "org/repo",
                            "RELEASE_DIR": str(rel_dir),
                            "TAG": tag,
                            "EXPECTED_PREV_TAG": prev_tag,
                            "EXPECTED_PREV_COMMIT": prev_commit,
                            "EXPECTED_COMMIT": sha1,
                            "CREATE_LOG": str(create_log),
                        },
                        cwd=base,
                    )
                    if expect_ok:
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertIn("CREATED", res.stdout)
                        expected_argv = ["release", "create", tag, "--verify-tag", "--generate-notes"]
                        if prev_tag:
                            expected_argv += ["--notes-start-tag", prev_tag]
                        expected_argv += expected_assets
                        self.assertEqual(create_log.read_text(encoding="utf-8").splitlines(), expected_argv)
                    else:
                        self.assertNotEqual(res.returncode, 0, case)
                        self.assertFalse(create_log.exists(), f"{case}: gh release create was unexpectedly called")
                        self.assertIn(err_substr, res.stderr, f"{case}: {res.stderr!r}")

            # Unset required variable fails immediately under -u before API calls.
            res_unset = self._run_step(
                "publish", "publish-release",
                env={"PATH": os.environ["PATH"]},
                cwd=base,
            )
            self.assertNotEqual(res_unset.returncode, 0)
