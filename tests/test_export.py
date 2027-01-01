import csv
import errno
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ft3_tools.__main__ import main as cli_main
from ft3_tools.catalog import load_catalog
from ft3_tools.export import (
    OUTPUTS,
    TACTIC_CSV,
    TACTIC_JSON,
    TECHNIQUE_CSV,
    TECHNIQUE_JSON,
    _csv_bytes,
    _json_bytes,
    render_catalog,
    stale_outputs,
    write_outputs,
)
from tests.helpers import ROOT, create_symlink_or_skip, os_without_nofollow, run_cli


EXPECTED_TACTIC_FIELDS = (
    "ID", "stix_id", "name", "description", "url", "created", "last_modified", "domain", "version",
)
EXPECTED_TECHNIQUE_JSON_FIELDS = (
    "id", "stix_id", "uuid", "name", "description", "url", "created", "last_modified",
    "domain", "version", "tactics", "detection", "data sources", "is_sub-technique",
    "sub-technique of", "defenses_bypassed", "contributors", "permissions_required",
    "supports_remote", "system_requirements", "impact_type", "effective_permissions",
    "relationship_citations",
)
EXPECTED_TECHNIQUE_CSV_FIELDS = (
    "id", "stix_id", "name", "description", "url", "created", "last_modified",
    "domain", "version", "tactics", "detection", "data sources", "is_sub-technique",
    "sub-technique of", "defenses_bypassed", "contributors", "permissions_required",
    "supports_remote", "system_requirements", "impact_type", "effective_permissions",
    "relationship_citations", "uuid",
)


class ExportTests(unittest.TestCase):
    def test_fixed_wire_dialect(self):
        self.assertEqual(
            _csv_bytes(({"id": "FT001", "description": 'one,\n"two"'},), ("id", "description")),
            b'id,description\r\nFT001,"one,\n""two"""',
        )
        self.assertEqual(
            _json_bytes(({"id": "FT001", "description": "caf\u00e9\nnext"},), ("id", "description")),
            b'[\n    {\n        "id": "FT001",\n        "description": "caf\\u00e9\\nnext"\n    }\n]',
        )

    def test_all_four_artifacts_byte_identical_and_split_uuid_order(self):
        catalog = load_catalog(ROOT)
        rendered = render_catalog(catalog)
        self.assertEqual(set(rendered), set(OUTPUTS))
        for name in OUTPUTS:
            self.assertEqual(rendered[name], (ROOT / name).read_bytes(), name)
        tactic_json = json.loads(rendered[TACTIC_JSON].decode("utf-8"))
        tactic_csv = list(csv.reader(io.StringIO(rendered[TACTIC_CSV].decode("utf-8"), newline="")))
        self.assertEqual(tuple(tactic_json[0].keys()), EXPECTED_TACTIC_FIELDS)
        self.assertEqual(tuple(tactic_csv[0]), EXPECTED_TACTIC_FIELDS)
        self.assertEqual(len(tactic_json), len(catalog.tactics))
        self.assertEqual([dict(zip(tactic_csv[0], r)) for r in tactic_csv[1:]], tactic_json)

        tech_json = json.loads(rendered[TECHNIQUE_JSON].decode("utf-8"))
        tech_csv = list(csv.reader(io.StringIO(rendered[TECHNIQUE_CSV].decode("utf-8"), newline="")))
        self.assertEqual(tuple(tech_json[0].keys()), EXPECTED_TECHNIQUE_JSON_FIELDS)
        self.assertEqual(tuple(tech_csv[0]), EXPECTED_TECHNIQUE_CSV_FIELDS)
        self.assertEqual(len(tech_json), len(catalog.techniques))
        self.assertEqual([dict(zip(tech_csv[0], r)) for r in tech_csv[1:]], tech_json)
        self.assertEqual(rendered, render_catalog(catalog))

    def test_build_then_check_missing_and_stale_detection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            rendered = render_catalog(load_catalog(root))
            self.assertEqual(stale_outputs(root, rendered), list(OUTPUTS))
            missing = run_cli("check", "--root", str(root))
            self.assertEqual(missing.returncode, 1)
            self.assertIn(TECHNIQUE_JSON, missing.stderr)

            build = run_cli("build", "--root", str(root))
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertIn(f"generated {len(OUTPUTS)} FT3 V1 catalog files", build.stdout)
            self.assertEqual(list(root.glob(".ft3-*")), [])

            check = run_cli("check", "--root", str(root))
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertIn("generated catalog files are current", check.stdout)

            path = root / TECHNIQUE_JSON
            path.write_bytes(path.read_bytes() + b"\n")
            stale = run_cli("check", "--root", str(root))
            self.assertEqual(stale.returncode, 1)
            self.assertIn(TECHNIQUE_JSON, stale.stderr)

    def test_invalid_source_fails_check_and_cannot_overwrite_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            existing = root / TECHNIQUE_JSON
            existing.write_bytes(b"previous output")
            first_id = load_catalog(root).techniques[0]["id"]
            source = root / f"catalog/techniques/{first_id}.yaml"
            source.write_text(f"id: {first_id}\nid: duplicate\n", encoding="utf-8", newline="\n")
            for action in ("build", "check"):
                result = run_cli(action, "--root", str(root))
                self.assertEqual(result.returncode, 1)
                self.assertIn("FT3 catalog error:", result.stderr)
                self.assertIn("duplicate key", result.stderr)
            self.assertEqual(existing.read_bytes(), b"previous output")

    def test_build_preserves_non_default_artifact_permissions(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            for name in OUTPUTS:
                path = root / name
                path.write_bytes(b"prior")
                if os.name != "nt":
                    path.chmod(0o640)
            result = run_cli("build", "--root", str(root))
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in OUTPUTS:
                st = (root / name).stat()
                if os.name == "nt":
                    self.assertTrue(stat.S_ISREG(st.st_mode))
                    self.assertTrue(bool(st.st_mode & stat.S_IWRITE))
                else:
                    self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)

    def _seed_outputs(self, root: Path) -> dict[str, bytes]:
        rendered: dict[str, bytes] = {}
        for name in OUTPUTS:
            (root / name).write_bytes(f"prior:{name}".encode("utf-8"))
            rendered[name] = f"next:{name}".encode("utf-8")
        return rendered

    def test_windows_read_only_target_allows_check_and_rejects_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = self._seed_outputs(root)
            for name in OUTPUTS:
                (root / name).write_bytes(rendered[name])
                (root / name).chmod(0o444)
            try:
                with patch("ft3_tools.export.os.name", "nt"):
                    self.assertEqual(stale_outputs(root, rendered), [])
                    with self.assertRaisesRegex(OSError, "read-only"):
                        write_outputs(root, rendered)
                self.assertEqual(list(root.glob(".ft3-*")), [])
            finally:
                for name in OUTPUTS:
                    (root / name).chmod(0o644)

    @unittest.skipIf(os.name == "nt", "POSIX umask semantics")
    def test_new_file_respects_posix_umask(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            result = run_cli("build", "--root", str(root), umask=0o027)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in OUTPUTS:
                self.assertEqual(stat.S_IMODE((root / name).stat().st_mode), 0o640)

    def test_write_outputs_works_without_fchmod(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            for name in OUTPUTS:
                (root / name).write_bytes(b"prior")
            rendered = render_catalog(load_catalog(root))
            with patch.object(os, "fchmod", None, create=True):
                write_outputs(root, rendered)
            for name in OUTPUTS:
                self.assertEqual((root / name).read_bytes(), rendered[name])
            self.assertEqual(list(root.glob(".ft3-*")), [])

    def test_staging_failure_cleans_temp_files_existing_and_new(self):
        for with_prior in (True, False):
            with self.subTest(with_prior=with_prior), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                shutil.copytree(ROOT / "catalog", root / "catalog")
                if with_prior:
                    for name in OUTPUTS:
                        (root / name).write_bytes(b"prior")
                rendered = render_catalog(load_catalog(root))
                with patch("ft3_tools.export.os.fsync", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        write_outputs(root, rendered)
                self.assertEqual(list(root.glob(".ft3-*")), [])
                for name in OUTPUTS:
                    if with_prior:
                        self.assertEqual((root / name).read_bytes(), b"prior")
                    else:
                        self.assertFalse((root / name).exists())

    def test_cleanup_failure_surfaces_on_success_and_primary_failure_via_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            for name in OUTPUTS:
                (root / name).write_bytes(b"prior")
            rendered = render_catalog(load_catalog(root))
            with patch.object(Path, "unlink", side_effect=OSError("unlink denied")):
                with self.assertRaisesRegex(OSError, "temporary file cleanup incomplete"):
                    write_outputs(root, rendered)
        # Combined replacement + rollback + cleanup failure surfaces both via CLI
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            self._seed_outputs(root)
            orig_replace = os.replace
            calls = 0

            def fail_replace_then_rollback(source, destination):
                nonlocal calls
                calls += 1
                if calls == 3:
                    raise OSError("replace boom")
                if calls >= 4:
                    raise OSError("rollback boom")
                return orig_replace(source, destination)

            stderr = io.StringIO()
            with (
                patch("ft3_tools.export.os.replace", side_effect=fail_replace_then_rollback),
                patch.object(Path, "unlink", side_effect=OSError("unlink denied")),
                patch("sys.stderr", stderr),
            ):
                rc = cli_main(["build", "--root", str(root)])
            self.assertEqual(rc, 1)
            self.assertIn("rollback incomplete", stderr.getvalue())
            self.assertIn("temporary file cleanup incomplete", stderr.getvalue())

    def test_rendered_validation_checks_keys_and_types(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(ValueError, "missing rendered outputs"):
                stale_outputs(root, {TACTIC_JSON: b"[]"})
            with self.assertRaisesRegex(ValueError, "missing rendered outputs"):
                write_outputs(root, {TACTIC_JSON: b"[]"})
            bad = {name: "not-bytes" for name in OUTPUTS}
            with self.assertRaisesRegex(TypeError, "must be bytes"):
                write_outputs(root, bad)  # type: ignore[arg-type]
            self.assertEqual(list(root.glob(".ft3-*")), [])

    def test_stale_outputs_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "public"
            root.mkdir()
            shutil.copytree(ROOT / "catalog", root / "catalog")
            rendered = render_catalog(load_catalog(root))
            for name in OUTPUTS:
                (root / name).write_bytes(rendered[name])
            outside = Path(temp) / "private-output"
            outside.write_bytes(rendered[OUTPUTS[0]])
            (root / OUTPUTS[0]).unlink()
            create_symlink_or_skip(self, root / OUTPUTS[0], outside)
            with self.assertRaisesRegex(OSError, "invalid generated output target"):
                stale_outputs(root, rendered)
            result = run_cli("check", "--root", str(root))
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid generated output target", result.stderr)

    def test_stale_outputs_rejects_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            rendered = render_catalog(load_catalog(root))
            (root / OUTPUTS[0]).mkdir()
            with self.assertRaisesRegex(OSError, "invalid generated output target"):
                stale_outputs(root, rendered)
            result = run_cli("check", "--root", str(root))
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid generated output target", result.stderr)

    def test_non_nofollow_fallback_and_inode_swap_rejection(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            rendered = render_catalog(load_catalog(root))
            with patch("ft3_tools.catalog.os", os_without_nofollow()):
                self.assertEqual(stale_outputs(root, rendered), list(OUTPUTS))
                write_outputs(root, rendered)
                self.assertEqual(stale_outputs(root, rendered), [])
                (root / OUTPUTS[0]).unlink()
                (root / OUTPUTS[0]).mkdir()
                with self.assertRaisesRegex(OSError, "invalid generated output target"):
                    stale_outputs(root, rendered)
                (root / OUTPUTS[0]).rmdir()
                (root / OUTPUTS[0]).write_bytes(rendered[OUTPUTS[0]])
                orig_fstat = os.fstat

                def swapped_fstat(fd):
                    st = orig_fstat(fd)
                    return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 1)

                with patch("ft3_tools.catalog.os", SimpleNamespace(**{**vars(os_without_nofollow()), "fstat": swapped_fstat})):
                    with self.assertRaisesRegex(OSError, "invalid generated output target"):
                        stale_outputs(root, rendered)

    def test_invalid_output_target_does_not_partially_replace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            for name in OUTPUTS:
                path = root / name
                if name == OUTPUTS[2]:
                    path.mkdir()
                else:
                    path.write_bytes(b"prior")
            result = run_cli("build", "--root", str(root))
            self.assertEqual(result.returncode, 1)
            self.assertIn("FT3 catalog error:", result.stderr)
            self.assertIn("invalid generated output target", result.stderr)
            for name in (OUTPUTS[0], OUTPUTS[1], OUTPUTS[3]):
                self.assertEqual((root / name).read_bytes(), b"prior")
            self.assertEqual(list(root.glob(".ft3-*")), [])

    def test_replacement_rollback_scenarios(self):
        # Interrupt right after os.replace completes rolls back that pending target too
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = self._seed_outputs(root)
            original_replace = os.replace
            calls = 0

            def interrupt_after_first(source, destination):
                nonlocal calls
                calls += 1
                result = original_replace(source, destination)
                if calls == 1:
                    raise KeyboardInterrupt("after replace")
                return result

            with patch("ft3_tools.export.os.replace", side_effect=interrupt_after_first):
                with self.assertRaises(KeyboardInterrupt):
                    write_outputs(root, rendered)
            for name in OUTPUTS:
                self.assertEqual((root / name).read_bytes(), f"prior:{name}".encode("utf-8"))
            self.assertEqual(list(root.glob(".ft3-*")), [])

        # Interrupt mid-rollback retains ALL unrestored backups
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = self._seed_outputs(root)
            original_replace = os.replace
            calls = 0

            def fail_then_interrupt_rollback(source, destination):
                nonlocal calls
                calls += 1
                if calls == 3:
                    raise OSError("primary boom")
                if calls == 4:
                    raise KeyboardInterrupt("interrupt rollback")
                return original_replace(source, destination)

            with patch("ft3_tools.export.os.replace", side_effect=fail_then_interrupt_rollback):
                with self.assertRaises(KeyboardInterrupt):
                    write_outputs(root, rendered)
            self.assertEqual(len(list(root.glob(".ft3-backup-*"))), 2)

        # Pending staged.lstat() OSError restores replaced outputs and retains ONLY pending's backup
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = self._seed_outputs(root)
            original_replace = os.replace
            original_lstat = Path.lstat
            calls = 0

            def fail_third_replace(source, destination):
                nonlocal calls
                calls += 1
                if calls == 3:
                    raise OSError("replace boom")
                return original_replace(source, destination)

            def fail_staged_lstat(path, *args, **kwargs):
                if path.name.startswith(".ft3-build-"):
                    raise OSError(errno.ELOOP, "loop")
                return original_lstat(path, *args, **kwargs)

            with (
                patch("ft3_tools.export.os.replace", side_effect=fail_third_replace),
                patch.object(Path, "lstat", autospec=True, side_effect=fail_staged_lstat),
            ):
                with self.assertRaisesRegex(OSError, "backup retained at"):
                    write_outputs(root, rendered)
            for name in OUTPUTS:
                self.assertEqual((root / name).read_bytes(), f"prior:{name}".encode("utf-8"))
            self.assertEqual(calls, 5)
            self.assertEqual(len(list(root.glob(".ft3-backup-*"))), 1)

        # New targets unlinked on OSError
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = {name: f"next:{name}".encode("utf-8") for name in OUTPUTS}
            original_replace = os.replace
            calls = 0

            def fail_third_new(source, destination):
                nonlocal calls
                calls += 1
                if calls == 3:
                    raise OSError("stop")
                return original_replace(source, destination)

            with patch("ft3_tools.export.os.replace", side_effect=fail_third_new):
                with self.assertRaisesRegex(OSError, "stop"):
                    write_outputs(root, rendered)
            for name in OUTPUTS:
                self.assertFalse((root / name).exists())
            self.assertEqual(list(root.glob(".ft3-*")), [])

    def test_rollback_incomplete_retains_backups_and_preserves_errors(self):
        for exc_cls in (OSError, KeyboardInterrupt):
            with self.subTest(exc=exc_cls.__name__), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                rendered = self._seed_outputs(root)
                original_replace = os.replace
                calls = 0

                def fail_then_fail_rollback(source, destination):
                    nonlocal calls
                    calls += 1
                    if calls == 3:
                        raise exc_cls("primary boom" if exc_cls is OSError else "ctrl-c")
                    if calls >= 4:
                        raise OSError("rollback boom")
                    return original_replace(source, destination)

                with patch("ft3_tools.export.os.replace", side_effect=fail_then_fail_rollback):
                    with self.assertRaises(exc_cls) as ctx:
                        write_outputs(root, rendered)
                # Both replaced targets' backups are retained when restoration fails
                retained = sorted(root.glob(".ft3-backup-*"))
                self.assertEqual(len(retained), 2)
                if exc_cls is OSError:
                    self.assertIn("primary boom", str(ctx.exception))
                    self.assertIn("backup retained at", str(ctx.exception))
                    self.assertIsInstance(ctx.exception.__cause__, OSError)
                else:
                    notes = getattr(ctx.exception, "__notes__", [])
                    self.assertTrue(any("backup retained at" in n for n in notes))
