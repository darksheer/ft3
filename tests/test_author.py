"""Tests for PR 5C authoring CLI (fmt, new, diff), StagedTransaction, and CLI error handling."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from ft3_tools import author
from ft3_tools.__main__ import _print_error_chain, main as cli_main
from ft3_tools.catalog import CatalogError, TECHNIQUE_JSON_FIELDS, load_catalog
from ft3_tools.export import (
    CommittedCleanupError,
    OUTPUTS,
    RollbackError,
    _stage_file,
    _write_fd,
    render_catalog,
    staged_replace,
    write_outputs,
)
from tests.helpers import ROOT, create_symlink_or_skip, run_cli
from tests.test_catalog import (
    SAMPLE_UUID_1,
    SAMPLE_UUID_2,
    SAMPLE_UUID_3,
    SAMPLE_UUID_4,
    SAMPLE_UUID_5,
    _commit_all,
    _init_git_repo,
    canonical_json,
    make_tactic,
    make_technique,
    write_fixture,
    write_yaml,
)


def _seed_git_catalog(root: Path, *, tactics=None, techniques=None, order=None, registry=None) -> str:
    _init_git_repo(root)
    kwargs = {"tactics": tactics, "techniques": techniques, "order": order}
    if registry is not None:
        kwargs["registry"] = registry
    write_fixture(root, **kwargs)
    rendered = render_catalog(load_catalog(root))
    for name in OUTPUTS:
        (root / name).write_bytes(rendered[name])
    return _commit_all(root, "initial catalog")


class AuthorTests(unittest.TestCase):
    def test_cli_no_subcommand_and_both_root_positions(self):
        no_cmd = run_cli()
        self.assertEqual(no_cmd.returncode, 2)
        with tempfile.TemporaryDirectory() as temp:
            empty_cwd = Path(temp) / "empty_cwd"
            empty_cwd.mkdir()
            root = Path(temp) / "repo"
            base = _seed_git_catalog(root)
            env = {**os.environ, "PYTHONPATH": str(ROOT)}
            for args in (
                ("--root", str(root), "check"),
                ("check", "--root", str(root)),
                ("--root", str(root), "build"),
                ("build", "--root", str(root)),
                ("--root", str(root), "fmt", "--check"),
                ("fmt", "--check", "--root", str(root)),
                ("--root", str(root), "diff", "--base", base),
                ("diff", "--base", base, "--root", str(root)),
            ):
                with self.subTest(args=args):
                    res = run_cli(*args, cwd=empty_cwd, env=env)
                    self.assertEqual(res.returncode, 0, res.stderr)
            # Both --root positions work for `new` from a distinct catalog-free cwd.
            for idx, args in enumerate((
                ("--root", str(root), "new", "--name", "TopA", "--tactic", "Reconnaissance", "--description", "Desc A"),
                ("new", "--name", "TopB", "--tactic", "Reconnaissance", "--description", "Desc B", "--root", str(root)),
            )):
                with self.subTest(new_pos=idx):
                    res = run_cli(*args, cwd=empty_cwd, env=env)
                    self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([r["id"] for r in load_catalog(root).techniques[-2:]], ["FT002", "FT003"])

    def test_fmt_live_and_normalization_and_rejections(self):
        # Live catalog is already canonical.
        self.assertEqual(cli_main(["fmt", "--check", "--root", str(ROOT)]), 0)

        # Repairs non-canonical registry whitespace and reversed-key order.yaml while preserving whitespace.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(ROOT / "catalog", root / "catalog")
            reg_path = root / "catalog/retired-uuids.json"
            reg_path.write_text('{"schema_version":1,"retired":[],"renumbered_ids":[]}', encoding="utf-8", newline="\n")
            order_path = root / "catalog/order.yaml"
            order_data = yaml.safe_load(order_path.read_text(encoding="utf-8"))
            order_path.write_text(
                yaml.safe_dump({"techniques": order_data["techniques"], "tactics": order_data["tactics"]}, sort_keys=False),
                encoding="utf-8",
                newline="\n",
            )
            # Dynamically discover all 29 legacy boundary-whitespace fields (22 description + 7 detection)
            # and scramble formatting on every affected YAML file (plus FT001) so `fmt` must rewrite them all.
            orig_cat = load_catalog(root)
            legacy_ws = {
                (t["id"], field): t[field]
                for t in orig_cat.techniques
                for field in ("description", "detection")
                if t[field] != t[field].strip()
            }
            self.assertEqual(sum(1 for _, f in legacy_ws if f == "description"), 22)
            self.assertEqual(sum(1 for _, f in legacy_ws if f == "detection"), 7)
            for tid in sorted({tid for tid, _ in legacy_ws} | {"FT001"}):
                tpath = root / "catalog/techniques" / f"{tid}.yaml"
                original_text = tpath.read_text(encoding="utf-8")
                scrambled_text = original_text.replace(f"id: {tid}", f"id:   {tid}", 1)
                self.assertNotEqual(scrambled_text, original_text, f"failed to scramble {tid}")
                tpath.write_text(scrambled_text, encoding="utf-8", newline="\n")
            ft001_path = root / "catalog/techniques/FT001.yaml"
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                self.assertEqual(cli_main(["fmt", "--check", "--root", str(root)]), 3)
            self.assertIn("order.yaml", stderr.getvalue())
            self.assertIn("retired-uuids.json", stderr.getvalue())
            # --check modifies nothing.
            self.assertIn("id:   FT001", ft001_path.read_text(encoding="utf-8"))
            # fmt leaves non-canonical reference-exceptions.json untouched.
            exc_path = root / "catalog/reference-exceptions.json"
            non_canon_exc = json.dumps(json.loads(exc_path.read_text(encoding="utf-8")), indent=4).encode("utf-8")
            exc_path.write_bytes(non_canon_exc)
            # fmt fixes every scrambled file, leaves reference-exceptions.json unchanged, and normalizes order.yaml key order.
            self.assertEqual(cli_main(["fmt", "--root", str(root)]), 0)
            self.assertEqual(cli_main(["fmt", "--check", "--root", str(root)]), 0)
            self.assertEqual(exc_path.read_bytes(), non_canon_exc)
            self.assertEqual(
                list(yaml.safe_load(order_path.read_text(encoding="utf-8")).keys()),
                ["tactics", "techniques"],
            )
            self.assertEqual(reg_path.read_bytes(), canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []}))
            after_by_id = {t["id"]: t for t in load_catalog(root).techniques}
            for (tid, field), expected_val in legacy_ws.items():
                self.assertEqual(after_by_id[tid][field], expected_val, f"{tid}.{field} whitespace drifted")
            # fmt exits 130 on KeyboardInterrupt with non-empty diagnostic for bare KeyboardInterrupt().
            stderr_int = io.StringIO()
            with patch("ft3_tools.author.load_catalog", side_effect=KeyboardInterrupt()), patch("sys.stderr", stderr_int):
                self.assertEqual(cli_main(["fmt", "--root", str(root)]), 130)
            self.assertIn("KeyboardInterrupt", stderr_int.getvalue())

        # Refuses booleans, CRLF, symlinks, and raw/escaped Unicode line separators.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            tpath = root / "catalog/techniques/FT001.yaml"
            orig = tpath.read_bytes()
            for payload in (
                orig.replace(b"'FALSE'", b"TRUE"),
                orig.replace(b"\n", b"\r\n"),
                orig.replace(b"A technique", "a\u2028b".encode("utf-8")),
                orig.replace(b"A technique", b'"a\\Lb"'),
                orig.replace(b"A technique", b'"a\\Pb"'),
                orig.replace(b"A technique", b'"a\\Nb"'),
            ):
                with self.subTest(payload=payload[:40]):
                    tpath.write_bytes(payload)
                    stderr = io.StringIO()
                    with patch("sys.stderr", stderr):
                        self.assertEqual(cli_main(["fmt", "--root", str(root)]), 1)
            tpath.write_bytes(orig)
            outside = Path(temp) / "ext.yaml"
            outside.write_bytes(orig)
            tpath.unlink()
            create_symlink_or_skip(self, tpath, outside)
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main(["fmt", "--root", str(root)]), 1)

    def test_python_o_roundtrip_and_escaped_line_separators(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            orig_tech = (root / "catalog/techniques/FT001.yaml").read_bytes()
            # Subprocess under python -O injecting bad safe_dump outputs for fmt and new.
            for cmd, bad_dump in (
                ("fmt", ""),
                ("fmt", "[]\n"),
                ("new", "reverse_order"),
            ):
                if bad_dump == "reverse_order":
                    patch_stmt = (
                        "_real_dump = yaml.safe_dump\n"
                        "def _rev_order(data, *a, **kw):\n"
                        "    if isinstance(data, dict) and list(data.keys()) == ['tactics', 'techniques']:\n"
                        "        return _real_dump({'techniques': data['techniques'], 'tactics': data['tactics']}, *a, **kw)\n"
                        "    return _real_dump(data, *a, **kw)\n"
                        "yaml.safe_dump = _rev_order\n"
                    )
                else:
                    patch_stmt = f"yaml.safe_dump = lambda *a, **kw: {bad_dump!r}\n"
                script = (
                    "import sys, yaml\n"
                    "from pathlib import Path\n"
                    "from ft3_tools.__main__ import main\n"
                    + patch_stmt
                    + (
                        f"rc = main(['fmt', '--root', {str(root)!r}])\n"
                        if cmd == "fmt"
                        else f"rc = main(['new', '--name', 'X', '--tactic', 'Reconnaissance', '--description', 'D', '--root', {str(root)!r}])\n"
                    )
                    + "sys.exit(rc)\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-O", "-c", script],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                with self.subTest(cmd=cmd, bad_dump=bad_dump):
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    self.assertIn("round-trip", proc.stderr)
                    self.assertNotIn("AttributeError", proc.stderr)
                    self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
                    self.assertEqual((root / "catalog/techniques/FT001.yaml").read_bytes(), orig_tech)
                    self.assertFalse((root / "catalog/techniques/FT002.yaml").exists())

            # Escaped \L, \P, \N rejected under python -O with unchanged contents.
            tpath = root / "catalog/techniques/FT001.yaml"
            for esc in (b'"a\\Lb"', b'"a\\Pb"', b'"a\\Nb"'):
                mut = orig_tech.replace(b"A technique", esc)
                tpath.write_bytes(mut)
                proc = subprocess.run(
                    [sys.executable, "-O", "-m", "ft3_tools", "check", "--root", str(root)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("Unicode line separator", proc.stderr)
                self.assertEqual(tpath.read_bytes(), mut)

    def test_write_outputs_extra_keys_and_path_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rendered = {name: b"x" for name in OUTPUTS}
            rendered["EXTRA.json"] = b"{}"
            with self.assertRaisesRegex(ValueError, "unexpected rendered outputs"):
                write_outputs(root, rendered)
            for bad_rel in (
                "",
                "/abs/file.yaml",
                "../escape.yaml",
                "catalog/../escape.yaml",
                r"\rooted\file.yaml",
                r"D:relative.yaml",
                r"sub\D:release",
                r"sub\D:tmp\release",
                r"\\server\share\file.yaml",
                "x.yaml:ads",
                "trailing.",
                "trailing ",
                "CON",
                "NUL.yaml",
                "NUL .yaml",
                "COM\u00b9.yaml",
                "LPT\u00b2.txt",
                "CONOUT$",
                "CONIN$",
                "sub/COM1.yaml",
            ):
                with self.subTest(bad_rel=bad_rel):
                    with self.assertRaises(ValueError):
                        with staged_replace(root, {bad_rel: b"data"}):
                            pass

            # Intermediate directory symlink rejected.
            write_fixture(root)
            outside_dir = Path(temp) / "outside_dir"
            outside_dir.mkdir()
            shutil.rmtree(root / "catalog/techniques")
            create_symlink_or_skip(self, root / "catalog/techniques", outside_dir)
            with self.assertRaisesRegex(CatalogError, "symlink"):
                with staged_replace(root, {"catalog/techniques/FT001.yaml": b"x"}):
                    pass

    def test_staged_transaction_semantics_and_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.txt").write_bytes(b"same")
            (root / "b.txt").write_bytes(b"orig-b")

            # Identical-byte replacement detected by inode check on rollback (avoid inode reuse).
            orig_ino = (root / "a.txt").stat().st_ino
            repl = root / "a.new"
            repl.write_bytes(b"same")
            repl_ino = repl.stat().st_ino
            self.assertNotEqual(repl_ino, orig_ino)
            tx = staged_replace(root, {"a.txt": b"same", "b.txt": b"new-b"}, auto_commit=False)
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with tx:
                    os.replace(repl, root / "a.txt")  # same bytes, guaranteed different inode
                    raise RuntimeError("boom")
            self.assertFalse(tx.all_restored)
            self.assertEqual((root / "a.txt").stat().st_ino, repl_ino)
            self.assertEqual((root / "b.txt").read_bytes(), b"orig-b")
            self.assertEqual(len(list(root.glob(".ft3-backup-*"))), 1)
            for p in root.glob(".ft3-*"):
                p.unlink()

            # Reusing a StagedTransaction instance is rejected before performing any I/O.
            tx_once = staged_replace(root, {"a.txt": b"once"}, auto_commit=True)
            with tx_once:
                pass
            with self.assertRaisesRegex(RuntimeError, "cannot be reused"):
                with tx_once:
                    pass
            self.assertEqual((root / "a.txt").read_bytes(), b"once")
            (root / "a.txt").write_bytes(b"orig-a")

            # Single KeyboardInterrupt right after os.replace completes rolls back via pre-recorded staged inode.
            (root / "a.txt").write_bytes(b"orig-a")
            (root / "b.txt").write_bytes(b"orig-b")
            orig_replace = os.replace
            calls = 0

            def interrupt_after_replace(src, dst):
                nonlocal calls
                calls += 1
                res = orig_replace(src, dst)
                if calls == 1:
                    raise KeyboardInterrupt("mid-replace")
                return res

            with patch("ft3_tools.export.os.replace", side_effect=interrupt_after_replace):
                with self.assertRaises(KeyboardInterrupt):
                    with staged_replace(root, {"a.txt": b"next-a", "b.txt": b"next-b"}):
                        pass
            self.assertEqual((root / "a.txt").read_bytes(), b"orig-a")
            self.assertEqual((root / "b.txt").read_bytes(), b"orig-b")
            self.assertEqual(list(root.glob(".ft3-*")), [])

            # Uncommitted normal exit (auto_commit=False) rolls back cleanly; raises RollbackError on failure.
            tx_ok = staged_replace(root, {"a.txt": b"tmp"}, auto_commit=False)
            with tx_ok:
                self.assertEqual((root / "a.txt").read_bytes(), b"tmp")
            self.assertEqual((root / "a.txt").read_bytes(), b"orig-a")
            self.assertTrue(tx_ok.all_restored)

            tx_rb = staged_replace(root, {"a.txt": b"tmp"}, auto_commit=False)
            with self.assertRaises(RollbackError):
                with tx_rb:
                    (root / "a.txt").write_bytes(b"intervening")
            for p in root.glob(".ft3-*"):
                p.unlink()

            # Single KeyboardInterrupt during normal uncommitted rollback cleans non-kept temps,
            # chains original body exception when present, and notes retained backups.
            tx_uncom_int = staged_replace(root, {"a.txt": b"tmp-a", "b.txt": b"tmp-b"}, auto_commit=False)
            with patch.object(tx_uncom_int, "_target_matches_staged", side_effect=KeyboardInterrupt("rb ctrl-c")):
                with self.assertRaises(KeyboardInterrupt) as rb_ctx:
                    with tx_uncom_int:
                        pass
            notes = getattr(rb_ctx.exception, "__notes__", ())
            self.assertTrue(any("rollback interrupted" in n for n in notes), notes)
            self.assertTrue(any("retained backup files:" in n for n in notes), notes)
            self.assertFalse(tx_uncom_int.all_restored)
            self.assertEqual(len(list(root.glob(".ft3-backup-*"))), 2)
            for p in root.glob(".ft3-*"):
                p.unlink()

            tx_body_int = staged_replace(root, {"a.txt": b"tmp-c"}, auto_commit=False)
            with patch.object(tx_body_int, "_target_matches_staged", side_effect=KeyboardInterrupt("rb ctrl-c 2")):
                with self.assertRaises(KeyboardInterrupt) as rbc_ctx:
                    with tx_body_int:
                        body_err = RuntimeError("body boom")
                        body_err.add_note("body note")
                        raise body_err
            self.assertIsInstance(rbc_ctx.exception.__cause__, RuntimeError)
            self.assertIn("body note", getattr(rbc_ctx.exception.__cause__, "__notes__", ()))
            for p in root.glob(".ft3-*"):
                p.unlink()

            # CommittedCleanupError on normal committed exit when unlink fails.
            with patch.object(Path, "unlink", side_effect=OSError("unlink fail")):
                with self.assertRaisesRegex(CommittedCleanupError, "temporary file cleanup incomplete"):
                    with staged_replace(root, {"a.txt": b"final"}, auto_commit=True):
                        pass
            self.assertEqual((root / "a.txt").read_bytes(), b"final")
            for p in root.glob(".ft3-*"):
                p.unlink()

            # Pending post-commit KeyboardInterrupt + cleanup OSError preserves KeyboardInterrupt (exit 130).
            stderr = io.StringIO()
            with (
                patch.object(Path, "unlink", side_effect=OSError("unlink fail")),
                patch("sys.stderr", stderr),
            ):
                with self.assertRaises(KeyboardInterrupt) as ctx:
                    tx_c = staged_replace(root, {"a.txt": b"final2"}, auto_commit=False)
                    with tx_c:
                        tx_c.commit()
                        raise KeyboardInterrupt("post-commit ctrl-c")
                self.assertTrue(any("cleanup incomplete" in n for n in getattr(ctx.exception, "__notes__", ())))
            self.assertEqual((root / "a.txt").read_bytes(), b"final2")
            for p in root.glob(".ft3-*"):
                p.unlink()

            # New KeyboardInterrupt raised inside __exit__ during committed cleanup keeps committed file & attaches note.
            orig_unlink = Path.unlink
            unlinked_once = False

            def interrupt_second_unlink(self_path, missing_ok=False):
                nonlocal unlinked_once
                if self_path.name.startswith(".ft3-backup-") and not unlinked_once:
                    unlinked_once = True
                    return orig_unlink(self_path, missing_ok=missing_ok)
                if self_path.name.startswith(".ft3-backup-"):
                    raise KeyboardInterrupt("exit cleanup ctrl-c")
                return orig_unlink(self_path, missing_ok=missing_ok)

            with patch.object(Path, "unlink", interrupt_second_unlink):
                with self.assertRaises(KeyboardInterrupt) as ctx2:
                    tx_c2 = staged_replace(root, {"a.txt": b"final3", "b.txt": b"final3-b"}, auto_commit=False)
                    with tx_c2:
                        tx_c2.commit()
                c2_notes = getattr(ctx2.exception, "__notes__", ())
                self.assertTrue(any("cleanup interrupted" in n for n in c2_notes))
                # Already-deleted temp/backup files must not be listed in leftover note.
                leftover_notes = [n for n in c2_notes if "verify leftover files:" in n]
                self.assertEqual(len(leftover_notes), 1)
                self.assertEqual(len(leftover_notes[0].split("verify leftover files: ", 1)[1].split(", ")), 1)
            self.assertEqual((root / "a.txt").read_bytes(), b"final3")
            for p in root.glob(".ft3-*"):
                p.unlink()

            # KeyboardInterrupt during argparse parsing returns 130 (SystemExit(2) propagates).
            with patch("argparse.ArgumentParser.parse_args", side_effect=KeyboardInterrupt("parse ctrl-c")), patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main(["check"]), 130)

            # Deterministic unit-level BrokenPipeError checks for check and build (exit 1, not 120).
            write_fixture(root)
            for name, payload in render_catalog(load_catalog(root)).items():
                (root / name).write_bytes(payload)
            for subcmd in ("check", "build"):
                with self.subTest(broken_pipe=subcmd):
                    fake_out = SimpleNamespace(
                        write=lambda _s: (_ for _ in ()).throw(BrokenPipeError("broken pipe")),
                        flush=lambda: None,
                    )
                    bp_err = io.StringIO()
                    with patch("sys.stdout", fake_out), patch("sys.stderr", bp_err):
                        self.assertEqual(cli_main([subcmd, "--root", str(root)]), 1)
                    self.assertIn("output error", bp_err.getvalue())

            # Shared CLI error printer handles cycles in __cause__/__context__ and emits all notes.
            a = OSError("outer")
            b = ValueError("inner")
            a.add_note("note-a")
            b.add_note("note-b")
            a.__cause__ = b
            b.__cause__ = a
            out = io.StringIO()
            with patch("sys.stderr", out):
                _print_error_chain(a)
            self.assertIn("note-a", out.getvalue())
            self.assertIn("note-b", out.getvalue())

    def test_write_fd_and_single_close_with_fd_reuse(self):
        # Short-write & zero/None write loop tests.
        chunks: list[bytes] = []
        responses = iter([2, 3, 1])
        with patch("ft3_tools.export.os.write", side_effect=lambda fd, view: (n := next(responses), chunks.append(bytes(view[:n])), n)[2]):
            _write_fd(99, b"abcdef")
        self.assertEqual(b"".join(chunks), b"abcdef")
        for bad_ret in (0, None):
            with patch("ft3_tools.export.os.write", return_value=bad_ret):
                with self.assertRaisesRegex(OSError, "short write"):
                    _write_fd(99, b"ab")

        # Descriptor-lifetime tracking with guaranteed numeric fd reuse in _stage_file().
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            real_open = os.open
            real_fstat = os.fstat
            real_fsync = os.fsync
            real_close = os.close
            forced_fd = 9001
            real_by_fake: dict[int, tuple[int, int]] = {}
            gen = 0
            opened_fds: list[int] = []
            closed_gens: list[int] = []

            def reuse_open(path, flags, mode=0o777):
                nonlocal gen
                gen += 1
                real_fd = real_open(path, flags, mode)
                # Verify previous generation was already closed before reuse.
                self.assertEqual(len(real_by_fake), 0)
                real_by_fake[forced_fd] = (real_fd, gen)
                opened_fds.append(forced_fd)
                return forced_fd

            def reuse_fstat(fd):
                return real_fstat(real_by_fake[fd][0])

            def reuse_fsync(fd):
                return real_fsync(real_by_fake[fd][0])

            def reuse_close(fd):
                real_fd, closed_gen = real_by_fake.pop(fd)
                closed_gens.append(closed_gen)
                return real_close(real_fd)

            temps: list[Path] = []
            with (
                patch("ft3_tools.export.os.open", side_effect=reuse_open),
                patch("ft3_tools.export.os.fstat", side_effect=reuse_fstat),
                patch("ft3_tools.export._write_fd", side_effect=lambda fd, data: Path(temps[-1]).write_bytes(data)),
                patch("ft3_tools.export.os.fsync", side_effect=reuse_fsync),
                patch("ft3_tools.export.os.close", side_effect=reuse_close),
            ):
                p1, _ = _stage_file(root, ".ft3-build-", b"one", None, temps)
                p2, _ = _stage_file(root, ".ft3-build-", b"two", None, temps)
            self.assertEqual(opened_fds, [forced_fd, forced_fd])
            self.assertEqual(closed_gens, [1, 2])
            self.assertEqual(real_by_fake, {})
            p1.unlink()
            p2.unlink()

            # Write error + os.close failure (OSError & KeyboardInterrupt) preserves primary exception & close note.
            for close_exc in (OSError("close boom"), KeyboardInterrupt("close ctrl-c")):
                temps2: list[Path] = []
                with (
                    patch("ft3_tools.export._write_fd", side_effect=OSError("write boom")),
                    patch("ft3_tools.export.os.close", side_effect=lambda fd: (real_close(fd), (_ for _ in ()).throw(close_exc))),
                ):
                    with self.assertRaisesRegex(OSError, "write boom") as ctx:
                        _stage_file(root, ".ft3-build-", b"x", None, temps2)
                    self.assertTrue(any("close failed" in n for n in getattr(ctx.exception, "__notes__", ())))
                for p in temps2:
                    p.unlink(missing_ok=True)

            # Standalone os.close failure propagates cleanly.
            temps3: list[Path] = []
            with patch("ft3_tools.export.os.close", side_effect=lambda fd: (real_close(fd), (_ for _ in ()).throw(OSError("standalone close")))):
                with self.assertRaisesRegex(OSError, "standalone close"):
                    _stage_file(root, ".ft3-build-", b"x", None, temps3)
            for p in temps3:
                p.unlink(missing_ok=True)

    def test_new_technique_allocation_modes_and_failure_paths(self):
        # Empty-technique synthetic catalog allocates FT001.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[], order={"tactics": ["FTA001"], "techniques": []})
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    cli_main([
                        "new", "--name", "First", "--tactic", "Reconnaissance",
                        "--description", "First tech", "--date", "02/01/2026", "--root", str(root),
                    ]),
                    0,
                )
            cat = load_catalog(root)
            self.assertEqual([r["id"] for r in cat.techniques], ["FT001"])
            self.assertEqual(tuple(cat.techniques[0].keys()), TECHNIQUE_JSON_FIELDS)
            if os.name == "nt":
                st = (root / "catalog/techniques/FT001.yaml").stat()
                self.assertTrue(stat.S_ISREG(st.st_mode))
                self.assertTrue(st.st_mode & stat.S_IWRITE)

        # POSIX non-executable mode (0o644 under 0o022).
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                res = run_cli(
                    "new", "--name", "Second", "--tactic", "Reconnaissance",
                    "--description", "Desc", "--root", str(root), umask=0o022,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                mode = stat.S_IMODE((root / "catalog/techniques/FT002.yaml").stat().st_mode)
                self.assertEqual(mode, 0o644)

        # Skips retired/renumbered IDs, ignores other parents' .999, permits dup names, inserts after last child.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1, name="Same"),
                    make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "TRUE", "sub-technique of": "FT001"}),
                    make_technique(id="FT002", uuid=SAMPLE_UUID_3),
                    make_technique(id="FT002.999", uuid=SAMPLE_UUID_4, **{"is_sub-technique": "TRUE", "sub-technique of": "FT002"}),
                ],
                registry={
                    "schema_version": 1,
                    "retired": [{"id": "FT005", "uuid": SAMPLE_UUID_5, "status": "deprecated", "date": "02/01/2026", "reason": "Gone", "replaced_by": []}],
                    "renumbered_ids": [{"old_id": "FT006", "uuid": SAMPLE_UUID_1, "date": "02/01/2026", "reason": "Moved"}],
                },
            )
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["new", "--name", "Same", "--tactic", "Reconnaissance", "--description", "Top", "--root", str(root)]), 0)
                self.assertEqual(cli_main(["new", "--name", "Child", "--tactic", "Reconnaissance", "--description", "Sub", "--parent", "FT001", "--root", str(root)]), 0)
            ids = [r["id"] for r in load_catalog(root).techniques]
            self.assertEqual(ids, ["FT001", "FT001.001", "FT001.002", "FT002", "FT002.999", "FT007"])
            # Refuses retired parent, >999 sub-technique, blank description, formula detection, line separators.
            for bad_args in (
                ("--parent", "FT005"),
                ("--parent", "FT002"),
                ("--description", "   "),
                ("--detection", "=SUM(1,2)"),
                ("--description", "a\u2028b"),
            ):
                base_args = ["new", "--name", "Bad", "--tactic", "Reconnaissance", "--root", str(root)]
                if "--description" not in bad_args:
                    base_args += ["--description", "Valid"]
                base_args += list(bad_args)
                with patch("sys.stderr", io.StringIO()):
                    self.assertEqual(cli_main(base_args), 1, bad_args)
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ids)

        # First sub-technique under a childless parent inserts right after parent.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT002", uuid=SAMPLE_UUID_2),
                ],
            )
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(
                    cli_main(["new", "--name", "Child1", "--tactic", "Reconnaissance", "--description", "D", "--parent", "FT001", "--root", str(root)]),
                    0,
                )
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT001.001", "FT002"])

        # Top-level technique ID space exhaustion (> FT999) exits 1 cleanly.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[make_technique(id="FT999", uuid=SAMPLE_UUID_1)])
            err_999 = io.StringIO()
            with patch("sys.stderr", err_999):
                self.assertEqual(
                    cli_main(["new", "--name", "Overflow", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertIn("> FT999", err_999.getvalue())

        # Pre-existing file never unlinked when O_EXCL fails (simulate race reaching os.open).
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            pre = root / "catalog/techniques/FT002.yaml"
            real_open = os.open
            saw_o_excl = False

            def race_open(path, flags, mode=0o777):
                nonlocal saw_o_excl
                if str(path).endswith("FT002.yaml"):
                    saw_o_excl = bool(flags & os.O_EXCL)
                    pre.write_bytes(b"keep-me")
                    raise FileExistsError(17, "File exists", str(path))
                return real_open(path, flags, mode)

            with patch("ft3_tools.author.os.open", side_effect=race_open), patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["new", "--name", "Dup", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertTrue(saw_o_excl)
            self.assertEqual(pre.read_bytes(), b"keep-me")
            self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
            self.assertEqual(list(root.glob(".ft3-*")), [])

        # Failed fstat (one-shot) closes fd once, restores order.yaml cleanly, leaves zero .ft3-* files, and reports uncertain path.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            stderr = io.StringIO()
            real_open = os.open
            real_close = os.close
            real_fstat = os.fstat
            ft002_fd: int | None = None
            ft002_gen_closed: set[int] = set()
            ft002_close_count = 0
            ft002_duplicate_close = False
            fired = False

            def track_open(path, flags, mode=0o777):
                nonlocal ft002_fd
                fd = real_open(path, flags, mode)
                if str(path).endswith("FT002.yaml"):
                    ft002_fd = fd
                    ft002_gen_closed.discard(fd)
                elif ft002_fd is not None and fd == ft002_fd:
                    ft002_gen_closed.discard(fd)
                    ft002_fd = None
                return fd

            def track_close(fd):
                nonlocal ft002_close_count, ft002_duplicate_close
                if ft002_fd is not None and fd == ft002_fd:
                    if fd in ft002_gen_closed:
                        ft002_duplicate_close = True
                    else:
                        ft002_gen_closed.add(fd)
                    ft002_close_count += 1
                return real_close(fd)

            def fail_ft002_fstat_once(fd):
                nonlocal fired
                if not fired and ft002_fd is not None and fd == ft002_fd and fd not in ft002_gen_closed:
                    fired = True
                    raise OSError("fstat boom")
                return real_fstat(fd)

            with (
                patch("ft3_tools.author.os.open", side_effect=track_open),
                patch("ft3_tools.author.os.close", side_effect=track_close),
                patch("ft3_tools.author.os.fstat", side_effect=fail_ft002_fstat_once),
                patch("sys.stderr", stderr),
            ):
                self.assertEqual(
                    cli_main(["new", "--name", "Fstat", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertTrue(fired)
            self.assertFalse(ft002_duplicate_close)
            self.assertEqual(ft002_close_count, 1)
            self.assertIn("uncertain created YAML state", stderr.getvalue())
            self.assertTrue((root / "catalog/techniques/FT002.yaml").exists())
            self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
            self.assertEqual(list(root.glob(".ft3-*")), [])

        # Write error + os.close failure in `new` preserves primary error, close note, and rolls back cleanly.
        for close_exc in (OSError("close fail"), KeyboardInterrupt("close int")):
            with self.subTest(new_close_exc=type(close_exc).__name__), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                orig_order = (root / "catalog/order.yaml").read_bytes()
                real_open = os.open
                real_close = os.close
                target_fd: int | None = None

                def open_track(path, flags, mode=0o777):
                    nonlocal target_fd
                    fd = real_open(path, flags, mode)
                    if str(path).endswith("FT002.yaml"):
                        target_fd = fd
                    return fd

                def close_fail(fd):
                    nonlocal target_fd
                    if target_fd is not None and fd == target_fd:
                        target_fd = None
                        real_close(fd)
                        raise close_exc
                    return real_close(fd)

                err_wc = io.StringIO()
                with (
                    patch("ft3_tools.author.os.open", side_effect=open_track),
                    patch("ft3_tools.author.os.close", side_effect=close_fail),
                    patch("ft3_tools.author._write_fd", side_effect=OSError("write fail")),
                    patch("sys.stderr", err_wc),
                ):
                    self.assertEqual(
                        cli_main(["new", "--name", "WcFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                        1,
                    )
                self.assertIn("write fail", err_wc.getvalue())
                self.assertIn("close failed", err_wc.getvalue())
                self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
                self.assertFalse((root / "catalog/techniques/FT002.yaml").exists())
                self.assertEqual(list(root.glob(".ft3-*")), [])

        # created_inode mismatch retains replacement FT002.yaml with manual-review warning.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            orig_load = author.load_catalog
            calls = 0

            def swap_inode_and_fail(p):
                nonlocal calls
                calls += 1
                if calls == 2:
                    repl = root / "ft002.repl"
                    repl.write_bytes(b"external-replacement")
                    os.replace(repl, root / "catalog/techniques/FT002.yaml")
                    raise CatalogError("after external swap")
                return orig_load(p)

            err_swap = io.StringIO()
            with patch("ft3_tools.author.load_catalog", side_effect=swap_inode_and_fail), patch("sys.stderr", err_swap):
                self.assertEqual(
                    cli_main(["new", "--name", "SwapIno", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertIn("created YAML inode mismatch", err_swap.getvalue())
            self.assertEqual((root / "catalog/techniques/FT002.yaml").read_bytes(), b"external-replacement")
            self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)

        # Post-commit CommittedCleanupError in `new` exits 1 with warning and keeps committed files.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_unlink = Path.unlink

            def fail_backup_unlink(self_path, missing_ok=False):
                if self_path.name.startswith(".ft3-backup-"):
                    raise OSError("backup unlink boom")
                return orig_unlink(self_path, missing_ok=missing_ok)

            err_cc = io.StringIO()
            with patch.object(Path, "unlink", fail_backup_unlink), patch("sys.stderr", err_cc):
                self.assertEqual(
                    cli_main(["new", "--name", "CcFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertIn("committed FT002 with cleanup warning", err_cc.getvalue())
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT002"])

        # Post-commit KeyboardInterrupt during cleanup in `new` exits 130 with committed ID note.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_unlink = Path.unlink

            def interrupt_backup_unlink(self_path, missing_ok=False):
                if self_path.name.startswith(".ft3-backup-"):
                    raise KeyboardInterrupt("post-commit cleanup ctrl-c")
                return orig_unlink(self_path, missing_ok=missing_ok)

            err_pci = io.StringIO()
            with patch.object(Path, "unlink", interrupt_backup_unlink), patch("sys.stderr", err_pci):
                self.assertEqual(
                    cli_main(["new", "--name", "PciFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    130,
                )
            self.assertIn("committed FT002", err_pci.getvalue())
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT002"])

        # Post-commit KeyboardInterrupt during stdout write() or flush() exits 130 with committed ID note.
        for fail_on in ("write", "flush"):
            with self.subTest(stdout_int=fail_on), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                fake_out = SimpleNamespace(
                    write=(lambda _s: (_ for _ in ()).throw(KeyboardInterrupt("out ctrl-c"))) if fail_on == "write" else (lambda _s: len(_s)),
                    flush=(lambda: (_ for _ in ()).throw(KeyboardInterrupt("flush ctrl-c"))) if fail_on == "flush" else (lambda: None),
                )
                err_out_int = io.StringIO()
                with patch("sys.stdout", fake_out), patch("sys.stderr", err_out_int):
                    self.assertEqual(
                        cli_main(["new", "--name", "OutInt", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                        130,
                    )
                self.assertIn("committed FT002; output interrupted", err_out_int.getvalue())
                self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT002"])

        # Deterministic unit-level BrokenPipeError mock on stdout in `new` exits 1 (not 120) with committed ID warning.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            fake_bp = SimpleNamespace(
                write=lambda _s: (_ for _ in ()).throw(BrokenPipeError("broken new pipe")),
                flush=lambda: None,
            )
            err_bp = io.StringIO()
            with patch("sys.stdout", fake_bp), patch("sys.stderr", err_bp):
                self.assertEqual(
                    cli_main(["new", "--name", "BpNew", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertIn("committed FT002 (output warning)", err_bp.getvalue())
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT002"])

        # Validation failure after order.yaml replace rolls back both order.yaml and created YAML.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            orig_load = author.load_catalog
            calls = 0

            def fail_second_load(p):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise CatalogError("post-write validation boom")
                return orig_load(p)

            with patch("ft3_tools.author.load_catalog", side_effect=fail_second_load), patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["new", "--name", "ValFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
            self.assertFalse((root / "catalog/techniques/FT002.yaml").exists())

        # Pre-commit KeyboardInterrupt during validation exits 130 after rollback.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_order = (root / "catalog/order.yaml").read_bytes()
            orig_load = author.load_catalog
            calls = 0

            def interrupt_second_load(p):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise KeyboardInterrupt("cancel")
                return orig_load(p)

            with patch("ft3_tools.author.load_catalog", side_effect=interrupt_second_load), patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    cli_main(["new", "--name", "IntFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    130,
                )
            self.assertEqual((root / "catalog/order.yaml").read_bytes(), orig_order)
            self.assertFalse((root / "catalog/techniques/FT002.yaml").exists())

        # When order.yaml restoration fails (tx.all_restored == False), retain BOTH created YAML and backup.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            orig_load = author.load_catalog
            calls = 0

            def intervene_and_fail(p):
                nonlocal calls
                calls += 1
                if calls == 2:
                    (root / "catalog/order.yaml").write_text("tactics: [FTA001]\ntechniques: []\n", encoding="utf-8")
                    raise CatalogError("post-write boom")
                return orig_load(p)

            stderr = io.StringIO()
            with patch("ft3_tools.author.load_catalog", side_effect=intervene_and_fail), patch("sys.stderr", stderr):
                self.assertEqual(
                    cli_main(["new", "--name", "Conflict", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                    1,
                )
            self.assertIn("both created YAML", stderr.getvalue())
            self.assertTrue((root / "catalog/techniques/FT002.yaml").exists())
            self.assertEqual(len(list(root.glob(".ft3-backup-*"))), 1)

        # Failing lstat / unlink on created YAML preserves primary exception + recovery path note.
        for target_fn, patch_target in (
            ("lstat", "ft3_tools.author.os.lstat"),
            ("unlink", Path),
        ):
            with self.subTest(rm_fail=target_fn), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                orig_load = author.load_catalog
                real_lstat = os.lstat
                calls = 0

                def fail_after_write(p):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise CatalogError("primary val fail")
                    return orig_load(p)

                def bad_lstat(p):
                    if str(p).endswith("FT002.yaml"):
                        raise OSError("lstat denied")
                    return real_lstat(p)

                stderr = io.StringIO()
                orig_unlink = Path.unlink

                def selective_unlink(self, missing_ok=False):
                    if self.name == "FT002.yaml":
                        raise OSError("unlink denied")
                    return orig_unlink(self, missing_ok=missing_ok)

                cm = patch(patch_target, side_effect=bad_lstat) if target_fn == "lstat" else patch.object(Path, "unlink", selective_unlink)
                with patch("ft3_tools.author.load_catalog", side_effect=fail_after_write), cm, patch("sys.stderr", stderr):
                    self.assertEqual(
                        cli_main(["new", "--name", "RmFail", "--tactic", "Reconnaissance", "--description", "D", "--root", str(root)]),
                        1,
                    )
                self.assertIn("primary val fail", stderr.getvalue())
                self.assertIn("failed to remove created YAML", stderr.getvalue())

        # Closed stdout pipe subprocess test: exits 1 (NOT 120!), valid committed files, committed-<ID> warning.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "ft3_tools", "new",
                    "--name", "Pipe", "--tactic", "Reconnaissance",
                    "--description", "Closed pipe", "--root", str(root),
                ],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            with proc:
                assert proc.stdout is not None and proc.stderr is not None
                proc.stdout.close()
                err = proc.stderr.read().decode("utf-8", errors="replace")
                rc = proc.wait(timeout=30)
            self.assertEqual(rc, 1, err)
            self.assertIn("committed FT002 (output warning)", err)
            self.assertEqual([r["id"] for r in load_catalog(root).techniques], ["FT001", "FT002"])

    def test_diff_categories_binary_lf_errors_and_git_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            base = _seed_git_catalog(
                repo,
                tactics=[make_tactic()],
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1, name="Keep"),
                    make_technique(id="FT002", uuid=SAMPLE_UUID_2, name="OldName"),
                    make_technique(id="FT003", uuid=SAMPLE_UUID_3, name="RetireMe"),
                ],
            )
            # Order-only change produces empty record diff.
            order_path = repo / "catalog/order.yaml"
            write_yaml(order_path, {"tactics": ["FTA001"], "techniques": ["FT003", "FT001", "FT002"]})
            with patch("sys.stdout", io.StringIO()) as out:
                self.assertEqual(cli_main(["diff", "--base", base, "--json", "--root", str(repo)]), 0)
            order_diff = json.loads(out.getvalue())
            for k in ("added", "retired", "renumbered", "renamed", "modified"):
                self.assertEqual(order_diff[k], [])

            # All categories: added (FT004), retired (FT003 -> FT004), renumbered+renamed+modified (FT002 -> FT010).
            (repo / "catalog/techniques/FT002.yaml").unlink()
            (repo / "catalog/techniques/FT003.yaml").unlink()
            write_yaml(repo / "catalog/techniques/FT010.yaml", make_technique(id="FT010", uuid=SAMPLE_UUID_2, name="NewName", description="Updated"))
            write_yaml(repo / "catalog/techniques/FT004.yaml", make_technique(id="FT004", uuid=SAMPLE_UUID_4, name="BrandNew"))
            write_yaml(order_path, {"tactics": ["FTA001"], "techniques": ["FT001", "FT010", "FT004"]})
            (repo / "catalog/retired-uuids.json").write_bytes(canonical_json({
                "schema_version": 1,
                "retired": [{"id": "FT003", "uuid": SAMPLE_UUID_3, "status": "revoked", "date": "02/01/2026", "reason": "Replaced", "replaced_by": [SAMPLE_UUID_4]}],
                "renumbered_ids": [{"old_id": "FT002", "uuid": SAMPLE_UUID_2, "date": "02/01/2026", "reason": "Moved"}],
            }))
            # Raw binary subprocess stdout LF check (text=False) with cwd != --root.
            proc = subprocess.run(
                [sys.executable, "-m", "ft3_tools", "diff", "--base", base, "--json", "--root", str(repo)],
                cwd=Path(temp),
                capture_output=True,
                text=False,
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": str(ROOT)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            self.assertNotIn(b"\r", proc.stdout)
            payload = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(proc.stdout, canonical_json(payload))
            self.assertFalse(payload["initial_release"])
            self.assertEqual([e["id"] for e in payload["added"]], ["FT004"])
            self.assertEqual([e["uuid"] for e in payload["retired"]], [SAMPLE_UUID_3])
            self.assertEqual(payload["renumbered"], [{"uuid": SAMPLE_UUID_2, "from_id": "FT002", "to_id": "FT010"}])
            self.assertEqual(payload["renamed"], [{"uuid": SAMPLE_UUID_2, "id": "FT010", "from_name": "OldName", "to_name": "NewName"}])
            self.assertEqual(payload["modified"], [{"uuid": SAMPLE_UUID_2, "id": "FT010", "changed_fields": ["description"]}])
            self.assertEqual(len(payload["retired_entries_added"]), 1)
            self.assertEqual(len(payload["renumbered_id_entries_added"]), 1)

            # Human-readable diff text output prints base ref and category counts.
            text_out = io.StringIO()
            with patch("sys.stdout", text_out):
                self.assertEqual(cli_main(["diff", "--base", base, "--root", str(repo)]), 0)
            for needle in (
                f"base: {base}",
                "added: 1",
                "retired: 1",
                "renumbered: 1",
                "renamed: 1",
                "modified: 1",
                "retired_entries_added: 1",
                "renumbered_id_entries_added: 1",
            ):
                self.assertIn(needle, text_out.getvalue())

            # Unrecorded retired entry and initial_release=True branches of build_diff_payload.
            cur_cat = load_catalog(repo)
            unrec = author.build_diff_payload(
                base_ref="HEAD",
                base_commit=base,
                base_rows_by_uuid={SAMPLE_UUID_5: dict(make_technique(id="FT099", uuid=SAMPLE_UUID_5))},
                base_by_id={"FT099": SAMPLE_UUID_5},
                base_retired={},
                base_renumbered={},
                current=cur_cat,
                initial_release=False,
            )
            self.assertEqual(
                unrec["retired"],
                [{"id": "FT099", "uuid": SAMPLE_UUID_5, "retired_id": None, "status": "unrecorded", "replaced_by": []}],
            )
            init_payload = author.build_diff_payload(
                base_ref=None,
                base_commit=None,
                base_rows_by_uuid=None,
                base_by_id=None,
                base_retired=None,
                base_renumbered=None,
                current=cur_cat,
                initial_release=True,
            )
            self.assertTrue(init_payload["initial_release"])
            self.assertIsNone(init_payload["base_ref"])
            self.assertIsNone(init_payload["base_commit"])
            self.assertEqual(len(init_payload["added"]), 3)
            self.assertEqual(init_payload["retired"], [])
            self.assertEqual(len(init_payload["retired_entries_added"]), 1)
            self.assertEqual(len(init_payload["renumbered_id_entries_added"]), 1)

            # build_diff_payload enforces required base fields via CatalogError (not stripped assert under python -O).
            with self.assertRaisesRegex(CatalogError, "baseline snapshot fields"):
                author.build_diff_payload(
                    base_ref="HEAD",
                    base_commit=base,
                    base_rows_by_uuid=None,
                    base_by_id=None,
                    base_retired=None,
                    base_renumbered=None,
                    current=cur_cat,
                    initial_release=False,
                )

            # Deterministic unit-level BrokenPipeError mock for diff --json (exit 1, not 120).
            # Patch sys.stdout so redirect_stream_to_devnull never alters the test runner's real fd 1.
            bp_diff_err = io.StringIO()
            with (
                patch("sys.stdout", io.StringIO()),
                patch("ft3_tools.author._write_stdout_bytes", side_effect=BrokenPipeError("broken diff pipe")),
                patch("sys.stderr", bp_diff_err),
            ):
                self.assertEqual(cli_main(["diff", "--base", base, "--json", "--root", str(repo)]), 1)
            self.assertIn("output error", bp_diff_err.getvalue())

            # Broken-pipe diff --json exits 1 with stderr diagnostic.
            pipe_proc = subprocess.Popen(
                [sys.executable, "-m", "ft3_tools", "diff", "--base", base, "--json", "--root", str(repo)],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            with pipe_proc:
                assert pipe_proc.stdout is not None and pipe_proc.stderr is not None
                pipe_proc.stdout.close()
                p_err = pipe_proc.stderr.read().decode("utf-8", errors="replace")
                self.assertEqual(pipe_proc.wait(timeout=30), 1, p_err)
            self.assertIn("output error", p_err)

            # Short-write & no-progress (0 / None) fixtures for _write_stdout_bytes.
            class FakeBuf:
                def __init__(self, returns):
                    self.returns = iter(returns)
                    self.buf = bytearray()

                def write(self, view):
                    n = next(self.returns)
                    if n is not None and n > 0:
                        self.buf.extend(view[:n])
                    return n

                def flush(self):
                    pass

            ok_buf = FakeBuf([2, 4])
            with patch("sys.stdout", SimpleNamespace(buffer=ok_buf)):
                author._write_stdout_bytes(b"abcdef")
            self.assertEqual(bytes(ok_buf.buf), b"abcdef")
            for bad in (0, None):
                with patch("sys.stdout", SimpleNamespace(buffer=FakeBuf([bad]))):
                    with self.assertRaisesRegex(OSError, "short write"):
                        author._write_stdout_bytes(b"ab")

            # Non-append-only registry against newer baseline exits 1.
            rendered = render_catalog(load_catalog(repo))
            for name in OUTPUTS:
                (repo / name).write_bytes(rendered[name])
            c_with_reg = _commit_all(repo, "with reg")
            (repo / "catalog/retired-uuids.json").write_bytes(canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []}))
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main(["diff", "--base", c_with_reg, "--json", "--root", str(repo)]), 1)

            # Real $GIT_DIR/info/grafts fails closed with cwd != root.
            other = Path(temp) / "other"
            other.mkdir()
            grafts = repo / ".git/info/grafts"
            grafts.parent.mkdir(parents=True, exist_ok=True)
            grafts.write_text(f"{base}\n", encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(other)
                with patch("sys.stderr", io.StringIO()):
                    self.assertEqual(cli_main(["diff", "--base", base, "--root", str(repo)]), 1)
            finally:
                os.chdir(old_cwd)
            grafts.unlink()

            # Subdirectory --root and ref injection rejected.
            sub = repo / "catalog"
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main(["diff", "--base", base, "--root", str(sub)]), 1)
                self.assertEqual(cli_main(["diff", "--base=--option", "--root", str(repo)]), 1)
                self.assertEqual(cli_main(["diff", "--base", "HEAD:FT3_Techniques.json", "--root", str(repo)]), 1)

            # Pre-registry baseline fails without --allow-missing-registry and passes with it.
            r_old = Path(temp) / "old"
            _init_git_repo(r_old)
            t1 = make_technique(id="FT001", uuid=SAMPLE_UUID_1)
            (r_old / "FT3_Techniques.json").write_bytes(canonical_json([t1]))
            c_old = _commit_all(r_old, "no reg")
            write_fixture(r_old, techniques=[t1])
            with patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main(["diff", "--base", c_old, "--root", str(r_old)]), 1)
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli_main(["diff", "--base", c_old, "--allow-missing-registry", "--root", str(r_old)]), 0)

    def test_diff_markdown_formatting_escaping_and_mutual_exclusion(self):
        # Initial release and empty diff.
        init_md = author.render_diff_markdown(
            {
                "schema_version": 1,
                "initial_release": True,
                "base_ref": None,
                "base_commit": None,
                "added": [{"id": "FT001", "uuid": SAMPLE_UUID_1, "name": "Alpha"}],
                "renamed": [],
                "renumbered": [],
                "modified": [],
                "retired": [],
                "retired_entries_added": [],
                "renumbered_id_entries_added": [],
            }
        )
        self.assertIn("**Baseline:** Initial release", init_md)
        self.assertIn("### Added (1)", init_md)
        self.assertTrue(init_md.endswith("\n") and not init_md.endswith("\n\n"))

        empty_md = author.render_diff_markdown(
            {
                "schema_version": 1,
                "initial_release": False,
                "base_ref": "v1.0.0",
                "base_commit": "a" * 40,
                "added": [],
                "renamed": [],
                "renumbered": [],
                "modified": [],
                "retired": [],
                "retired_entries_added": [],
                "renumbered_id_entries_added": [],
            }
        )
        self.assertIn("No technique or registry changes.", empty_md)

        # All 7 categories + unrecorded retired + escaping + non-ASCII em-dash.
        tricky = "Foo|Bar `baz`\n<script> @user #123 — test"
        full_md = author.render_diff_markdown(
            {
                "schema_version": 1,
                "initial_release": False,
                "base_ref": "ref`tick",
                "base_commit": "b" * 40,
                "added": [{"id": "FT010", "uuid": SAMPLE_UUID_1, "name": tricky}],
                "renamed": [
                    {
                        "id": "FT011",
                        "uuid": SAMPLE_UUID_2,
                        "from_name": "Old|Name",
                        "to_name": "New<Name>",
                    }
                ],
                "renumbered": [{"uuid": SAMPLE_UUID_1, "from_id": "FT002", "to_id": "FT012"}],
                "modified": [{"uuid": SAMPLE_UUID_2, "id": "FT011", "changed_fields": ["description", "detection"]}],
                "retired": [
                    {
                        "id": "FT003",
                        "uuid": SAMPLE_UUID_1,
                        "retired_id": None,
                        "status": "unrecorded",
                        "replaced_by": [],
                    },
                    {
                        "id": "FT004",
                        "uuid": SAMPLE_UUID_2,
                        "retired_id": "FT004",
                        "status": "revoked",
                        "replaced_by": [SAMPLE_UUID_1],
                    },
                ],
                "retired_entries_added": [
                    {
                        "id": "FT004",
                        "uuid": SAMPLE_UUID_2,
                        "status": "revoked",
                        "date": "01/02/2027",
                        "reason": "Superseded @team #99",
                        "replaced_by": [SAMPLE_UUID_1],
                    }
                ],
                "renumbered_id_entries_added": [
                    {
                        "old_id": "FT002",
                        "uuid": SAMPLE_UUID_1,
                        "date": "01/02/2027",
                        "reason": "Moved | aligned",
                    }
                ],
            }
        )
        for heading in (
            "### Added (1)",
            "### Renamed (1)",
            "### Renumbered (1)",
            "### Modified (1)",
            "### Retired / Revoked (2)",
            "### Registry: Retired Entries Added (1)",
            "### Registry: Renumbered ID Entries Added (1)",
        ):
            self.assertIn(heading, full_md)
        self.assertIn(r"Foo\|Bar \`baz\` \<script\> \@user \#123 — test", full_md)
        self.assertIn("``ref`tick``", full_md)
        self.assertIn("unrecorded", full_md)
        self.assertNotIn("<script>", full_md)
        self.assertTrue(full_md.endswith("\n") and not full_md.endswith("\n\n"))

        # CLI mutual exclusion exits 2; non-ASCII --markdown & broken-pipe work cleanly.
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            _init_git_repo(repo)
            t1 = make_technique(id="FT001", uuid=SAMPLE_UUID_1, name="Alpha — Test")
            write_fixture(repo, techniques=[t1])
            rendered = render_catalog(load_catalog(repo))
            for name in OUTPUTS:
                (repo / name).write_bytes(rendered[name])
            base = _commit_all(repo, "base")

            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as cm:
                cli_main(["diff", "--base", base, "--json", "--markdown", "--root", str(repo)])
            self.assertEqual(cm.exception.code, 2)

            out = io.StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(cli_main(["diff", "--base", base, "--markdown", "--root", str(repo)]), 0)
            self.assertIn("No technique or registry changes.", out.getvalue())

            with self.assertRaises(CatalogError):
                author.diff_catalog(repo, base, as_json=True, as_markdown=True)

            class _BrokenStdout:
                def write(self, _data):
                    raise BrokenPipeError(32, "Broken pipe")

                def flush(self):
                    pass

            with patch("sys.stdout", _BrokenStdout()), patch("sys.stderr", io.StringIO()), patch("ft3_tools.author.redirect_stream_to_devnull"):
                self.assertEqual(cli_main(["diff", "--base", base, "--markdown", "--root", str(repo)]), 1)

    def test_github_issue_templates_valid_and_synced(self):
        from ft3_tools.catalog import StrictLoader

        tmpl_dir = ROOT / ".github/ISSUE_TEMPLATE"
        expected_tactics = [t["name"] for t in load_catalog(ROOT).tactics]
        self.assertEqual(len(expected_tactics), 12)

        for fname in ("new-technique.yml", "update-technique.yml", "config.yml"):
            raw = (tmpl_dir / fname).read_text(encoding="utf-8")
            self.assertNotIn("\r", raw, fname)
            self.assertNotIn("darksheer/ft3", raw, fname)

        cfg = yaml.load((tmpl_dir / "config.yml").read_text(encoding="utf-8"), Loader=StrictLoader)
        self.assertIs(type(cfg["blank_issues_enabled"]), bool)
        self.assertIsInstance(cfg.get("contact_links"), list)
        for link in cfg["contact_links"]:
            self.assertIsInstance(link["name"], str)
            self.assertTrue(link["url"].startswith("https://"))
            self.assertIsInstance(link["about"], str)

        id_re = re.compile(r"^[A-Za-z0-9_-]+\Z")
        for fname in ("new-technique.yml", "update-technique.yml"):
            form = yaml.load((tmpl_dir / fname).read_text(encoding="utf-8"), Loader=StrictLoader)
            self.assertIsInstance(form["name"], str)
            self.assertIsInstance(form["description"], str)
            self.assertIsInstance(form["body"], list)
            seen_ids: set[str] = set()
            for item in form["body"]:
                self.assertIn(item["type"], {"markdown", "input", "textarea", "dropdown", "checkboxes"})
                if item["type"] == "markdown":
                    self.assertIsInstance(item["attributes"]["value"], str)
                    continue
                item_id = item["id"]
                self.assertIsInstance(item_id, str)
                self.assertRegex(item_id, id_re)
                self.assertNotIn(item_id, seen_ids, f"duplicate id {item_id} in {fname}")
                seen_ids.add(item_id)
                self.assertIsInstance(item["attributes"]["label"], str)
                if item["type"] == "dropdown":
                    opts = item["attributes"]["options"]
                    self.assertIsInstance(opts, list)
                    self.assertTrue(all(type(o) is str for o in opts), f"non-string option in {fname}")
                    if fname == "new-technique.yml" and item_id == "tactic":
                        self.assertIs(item["attributes"].get("multiple"), False)
                        self.assertEqual(opts, expected_tactics)
