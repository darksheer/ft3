import os
import shutil
import tempfile
import unittest
from pathlib import Path

from ft3_tools.export import OUTPUTS
from tests.helpers import ROOT, run_cli


class PortabilityTests(unittest.TestCase):
    def test_isolated_copy_checks_and_builds(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "ft3-copy"
            root.mkdir()
            shutil.copytree(ROOT / "catalog", root / "catalog")
            shutil.copytree(
                ROOT / "ft3_tools",
                root / "ft3_tools",
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            for name in OUTPUTS:
                shutil.copy2(ROOT / name, root / name)
            environment = os.environ.copy()
            environment.pop("PYTHONPATH", None)
            environment["HOME"] = str(root)
            environment["USERPROFILE"] = str(root)
            environment["PYTHONNOUSERSITE"] = "1"
            check = run_cli("check", cwd=root, env=environment)
            self.assertEqual(check.returncode, 0, check.stderr)
            (root / OUTPUTS[0]).unlink()
            build = run_cli("build", cwd=root, env=environment)
            self.assertEqual(build.returncode, 0, build.stderr)
            recheck = run_cli("check", cwd=root, env=environment)
            self.assertEqual(recheck.returncode, 0, recheck.stderr)
            self.assertEqual(list(root.glob(".ft3-*")), [])
