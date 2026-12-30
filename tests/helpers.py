import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def create_symlink_or_skip(test: unittest.TestCase, link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            test.skipTest("Windows symlink privilege unavailable (WinError 1314)")
        raise


def os_without_nofollow() -> SimpleNamespace:
    return SimpleNamespace(**{k: v for k, v in vars(os).items() if k != "O_NOFOLLOW"})


def run_cli(
    *args: str, cwd: Path = ROOT, env: dict[str, str] | None = None, umask: int = -1
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy() if env is None else env.copy()
    run_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "ft3_tools", *args],
        cwd=cwd,
        env=run_env,
        umask=umask,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
