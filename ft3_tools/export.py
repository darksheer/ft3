"""Deterministic V1 JSON and CSV projections from authored YAML."""

from __future__ import annotations

import csv
import errno
import io
import json
import ntpath
import os
import secrets
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path, PureWindowsPath
from types import TracebackType

from .catalog import (
    Catalog,
    TACTIC_FIELDS,
    TECHNIQUE_CSV_FIELDS,
    TECHNIQUE_JSON_FIELDS,
    _require_catalog_dir,
    read_regular_file_with_identity,
)


TACTIC_JSON = "FT3_Tactics.json"
TECHNIQUE_JSON = "FT3_Techniques.json"
TACTIC_CSV = "Fraud Tools Tactics and Techniques - FT3 - Tactics.csv"
TECHNIQUE_CSV = "Fraud Tools Tactics and Techniques - FT3 - Techniques.csv"
OUTPUTS: tuple[str, ...] = (TACTIC_JSON, TECHNIQUE_JSON, TACTIC_CSV, TECHNIQUE_CSV)


class CommittedCleanupError(OSError):
    """Raised when cleanup fails after a transaction has already committed."""


class RollbackError(OSError):
    """Raised when rollback or cleanup fails on an uncommitted normal exit."""


def _json_bytes(rows: Sequence[Mapping[str, str]], fields: tuple[str, ...]) -> bytes:
    ordered = [{field: row[field] for field in fields} for row in rows]
    return json.dumps(ordered, indent=4, ensure_ascii=True).encode("utf-8")


def _csv_bytes(rows: Sequence[Mapping[str, str]], fields: tuple[str, ...]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(fields)
    for row in rows:
        writer.writerow([row[field] for field in fields])
    return stream.getvalue().removesuffix("\r\n").encode("utf-8")


def render_catalog(catalog: Catalog) -> dict[str, bytes]:
    """Render the four legacy artifact paths without reading or writing them."""
    return {
        TACTIC_JSON: _json_bytes(catalog.tactics, TACTIC_FIELDS),
        TECHNIQUE_JSON: _json_bytes(catalog.techniques, TECHNIQUE_JSON_FIELDS),
        TACTIC_CSV: _csv_bytes(catalog.tactics, TACTIC_FIELDS),
        TECHNIQUE_CSV: _csv_bytes(catalog.techniques, TECHNIQUE_CSV_FIELDS),
    }


def _read_existing_target(target: Path) -> tuple[bytes, int, int, int] | None:
    try:
        return read_regular_file_with_identity(target)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.EISDIR, errno.EINVAL):
            raise OSError(f"invalid generated output target: {target}") from exc
        raise


def _check_rendered(rendered: Mapping[str, bytes]) -> None:
    missing = [name for name in OUTPUTS if name not in rendered]
    if missing:
        raise ValueError(f"missing rendered outputs: {', '.join(missing)}")
    extra = sorted(set(rendered) - set(OUTPUTS))
    if extra:
        raise ValueError(f"unexpected rendered outputs: {', '.join(extra)}")
    for name in OUTPUTS:
        if not isinstance(rendered[name], bytes):
            raise TypeError(f"rendered output {name} must be bytes")


def stale_outputs(root: Path, rendered: Mapping[str, bytes]) -> list[str]:
    """Return missing or byte-stale artifact names in stable order."""
    _check_rendered(rendered)
    return [
        name
        for name in OUTPUTS
        if (existing := _read_existing_target(root / name)) is None or existing[0] != rendered[name]
    ]


def _write_fd(fd: int, data: bytes) -> None:
    """Write all bytes directly to a raw file descriptor without closing it."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written is None or written <= 0:
            raise OSError("short write on file descriptor")
        view = view[written:]


def _is_windows_reserved(part: str) -> bool:
    isreserved = getattr(ntpath, "isreserved", None)
    if isreserved is not None:
        return bool(isreserved(part))
    return PureWindowsPath(part).is_reserved()


def _validate_rel_path(root: Path, rel: str) -> Path:
    """Reject absolute, Windows-anchored/embedded-drive, reserved, and escaping paths; check parent dirs."""
    if not rel or "\x00" in rel:
        raise ValueError(f"invalid relative target path: {rel!r}")
    if Path(rel).is_absolute():
        raise ValueError(f"absolute target path is not allowed: {rel!r}")
    win = PureWindowsPath(rel)
    if win.drive or win.root or win.anchor:
        raise ValueError(f"Windows anchored or drive-qualified path is not allowed: {rel!r}")
    parts = win.parts
    if not parts:
        raise ValueError(f"invalid relative target path: {rel!r}")
    for part in parts:
        if part in (".", ".."):
            raise ValueError(f"path traversal component is not allowed: {rel!r}")
        if ":" in part:
            raise ValueError(f"colon is not allowed in path component: {rel!r}")
        if part.endswith((".", " ")):
            raise ValueError(f"trailing dot or space is not allowed in path component: {rel!r}")
        if _is_windows_reserved(part):
            raise ValueError(f"Windows reserved device name is not allowed: {rel!r}")
        part_win = PureWindowsPath(part)
        if part_win.drive or part_win.root or part_win.anchor:
            raise ValueError(f"embedded Windows drive/root/anchor component is not allowed: {rel!r}")
    # Validate intermediate directories strictly below root (never root itself or ancestors).
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        _require_catalog_dir(cur)
    return cur / parts[-1]


def _stage_file(
    root: Path,
    prefix: str,
    data: bytes,
    mode: int | None,
    temp_paths: list[Path],
) -> tuple[Path, tuple[int, int]]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    create_mode = 0o666 if mode is None else 0o600
    fd: int | None = None
    candidate: Path | None = None
    for _ in range(64):
        probe = root / f"{prefix}{secrets.token_hex(6)}"
        try:
            fd = os.open(probe, flags, create_mode)
        except FileExistsError:
            continue
        candidate = probe
        break
    else:
        raise OSError(f"unable to allocate unique temporary file in {root}")
    assert fd is not None and candidate is not None
    try:
        temp_paths.append(candidate)
    except BaseException:
        try:
            os.close(fd)
        finally:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    fchmod = getattr(os, "fchmod", None)
    write_exc: BaseException | None = None
    try:
        st = os.fstat(fd)
        _write_fd(fd, data)
        if mode is not None and fchmod is not None:
            fchmod(fd, mode)
        os.fsync(fd)
    except BaseException as exc:
        write_exc = exc
        raise
    finally:
        close_fd = fd
        fd = None
        try:
            os.close(close_fd)
        except BaseException as close_err:
            if write_exc is not None:
                write_exc.add_note(f"close failed for {candidate}: {close_err}")
            else:
                raise
    return candidate, (st.st_dev, st.st_ino)


class StagedTransaction:
    """Minimal atomic-replace transaction with single-KeyboardInterrupt rollback safety.

    Deterministic rollback and diagnostic preservation apply to a single OSError,
    validation error, or KeyboardInterrupt inside transactional operations.
    Asynchronous KeyboardInterrupt at context-manager entry/exit handoff or during
    os.open acquisition, 2+ interrupts during failure recovery, concurrent external
    writers, and SIGKILL/power loss are best-effort (recover manually via retained
    .ft3-* files).
    """

    def __init__(
        self,
        root: Path,
        updates: Mapping[str, bytes],
        *,
        expected: Mapping[str, tuple[bytes, int, int]] | None = None,
        auto_commit: bool = True,
    ) -> None:
        self.root = root
        self.updates = dict(updates)
        self.expected = dict(expected) if expected is not None else None
        self.auto_commit = auto_commit
        self.committed = False
        self.all_restored = True
        self.rollback_errors: list[str] = []
        self.cleanup_errors: list[str] = []
        self._temp_paths: list[Path] = []
        self._keep_paths: set[Path] = set()
        self._targets: dict[str, Path] = {}
        self._staged: dict[str, Path] = {}
        self._staged_inodes: dict[str, tuple[int, int]] = {}
        self._backups: dict[str, Path | None] = {}
        self._replaced: list[str] = []
        self._pending: str | None = None
        self._entered = False

    def commit(self) -> None:
        self.committed = True

    def _target_matches_staged(self, name: str) -> tuple[bool, str | None]:
        target = self._targets[name]
        try:
            data, _mode, dev, ino = read_regular_file_with_identity(target)
        except OSError as exc:
            return False, f"cannot verify staged target {target}: {exc}"
        if (dev, ino) != self._staged_inodes[name]:
            return False, f"target inode changed before rollback: {target}"
        if data != self.updates[name]:
            return False, f"target contents changed before rollback: {target}"
        return True, None

    def _rollback(self) -> None:
        rollback_errors: list[str] = []
        keep_targets = list(self._replaced)
        pending = self._pending
        if pending is not None and pending not in self._replaced:
            try:
                self._staged[pending].lstat()
            except FileNotFoundError:
                self._replaced.append(pending)
                keep_targets.append(pending)
            except OSError as error:
                keep_targets.append(pending)
                pending_backup = self._backups[pending]
                if pending_backup is not None:
                    rollback_errors.append(
                        f"{pending}: cannot inspect staged file: {error} (backup retained at {pending_backup})"
                    )
                else:
                    rollback_errors.append(f"{pending}: cannot inspect staged file: {error}")
        self._keep_paths = {self._backups[n] for n in keep_targets if self._backups[n] is not None}
        for name in reversed(self._replaced):
            backup_path = self._backups[name]
            target = self._targets[name]
            matches, conflict = self._target_matches_staged(name)
            if not matches:
                if backup_path is not None:
                    rollback_errors.append(f"{name}: {conflict} (backup retained at {backup_path})")
                else:
                    rollback_errors.append(f"{name}: {conflict}")
                continue
            try:
                if backup_path is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(backup_path, target)
                    self._keep_paths.discard(backup_path)
            except OSError as error:
                if backup_path is not None:
                    rollback_errors.append(f"{name}: {error} (backup retained at {backup_path})")
                else:
                    rollback_errors.append(f"{name}: {error}")
        self.rollback_errors = rollback_errors
        self.all_restored = len(rollback_errors) == 0

    def _cleanup_temps(self) -> None:
        cleanup_errors: list[str] = []
        for path in self._temp_paths:
            if path in self._keep_paths:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                cleanup_errors.append(f"{path}: {error}")
        self.cleanup_errors = cleanup_errors

    def __enter__(self) -> StagedTransaction:
        if self._entered:
            raise RuntimeError("StagedTransaction cannot be reused")
        self._entered = True
        primary: BaseException | None = None
        try:
            for name in self.updates:
                self._targets[name] = _validate_rel_path(self.root, name)
            existing = {name: _read_existing_target(self._targets[name]) for name in self.updates}
            if os.name == "nt":
                for name, prior in existing.items():
                    if prior is not None and not (prior[1] & stat.S_IWRITE):
                        raise OSError(f"invalid generated output target (read-only): {self._targets[name]}")
            for name, payload in self.updates.items():
                prior = existing[name]
                if prior is None:
                    staged_path, staged_inode = _stage_file(
                        self.root, ".ft3-build-", payload, None, self._temp_paths
                    )
                    self._staged[name] = staged_path
                    self._staged_inodes[name] = staged_inode
                    self._backups[name] = None
                else:
                    prior_bytes, mode, _dev, _ino = prior
                    staged_path, staged_inode = _stage_file(
                        self.root, ".ft3-build-", payload, mode, self._temp_paths
                    )
                    backup_path, _backup_inode = _stage_file(
                        self.root, ".ft3-backup-", prior_bytes, mode, self._temp_paths
                    )
                    self._staged[name] = staged_path
                    self._staged_inodes[name] = staged_inode
                    self._backups[name] = backup_path
            self._keep_paths = {p for p in self._backups.values() if p is not None}
            for name in self.updates:
                if self.expected is not None and name in self.expected:
                    current = _read_existing_target(self._targets[name])
                    exp_bytes, exp_dev, exp_ino = self.expected[name]
                    if current is None or (current[0], current[2], current[3]) != (exp_bytes, exp_dev, exp_ino):
                        raise OSError(f"target changed before replace: {self._targets[name]}")
                self.all_restored = False
                self._pending = name
                os.replace(self._staged[name], self._targets[name])
                self._replaced.append(name)
                self._pending = None
            return self
        except BaseException as failure:
            primary = failure
            self._rollback()
            if self.rollback_errors:
                if isinstance(failure, OSError):
                    primary = OSError(
                        f"{failure}; rollback incomplete: {'; '.join(self.rollback_errors)}"
                    )
                    raise primary from failure
                failure.add_note(f"rollback incomplete: {'; '.join(self.rollback_errors)}")
            raise
        finally:
            if primary is not None:
                self._cleanup_temps()
                if self.cleanup_errors:
                    primary.add_note(
                        f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}"
                    )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        if self.committed or (exc_type is None and self.auto_commit):
            self.committed = True
            self._keep_paths.clear()
            try:
                self._cleanup_temps()
            except BaseException as cleanup_exc:
                leftover = sorted(
                    str(p)
                    for p in self._temp_paths
                    if p not in self._keep_paths and os.path.lexists(p)
                )
                if leftover:
                    cleanup_exc.add_note(
                        f"temporary file cleanup interrupted; verify leftover files: {', '.join(leftover)}"
                    )
                if exc is not None:
                    raise cleanup_exc from exc
                raise
            if self.cleanup_errors:
                msg = f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}"
                if exc is None:
                    raise CommittedCleanupError(msg)
                exc.add_note(msg)
            return False

        # Uncommitted exit: roll back replacements and clean up non-retained temps.
        try:
            self._rollback()
        except BaseException as rb_exc:
            if exc is not None:
                rb_exc.add_note(f"during handling of {type(exc).__name__}: {exc}")
            rb_exc.add_note("rollback interrupted; inspect replaced targets manually")
            try:
                self._cleanup_temps()
            except BaseException as cleanup_exc:
                rb_exc.add_note(f"temporary file cleanup interrupted: {cleanup_exc}")
            if self.cleanup_errors:
                rb_exc.add_note(
                    f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}"
                )
            retained = sorted(str(p) for p in self._keep_paths if os.path.lexists(p))
            if retained:
                rb_exc.add_note(f"retained backup files: {', '.join(retained)}")
            leftover = sorted(
                str(p)
                for p in self._temp_paths
                if p not in self._keep_paths and os.path.lexists(p)
            )
            if leftover:
                rb_exc.add_note(f"leftover temporary files: {', '.join(leftover)}")
            if exc is not None:
                raise rb_exc from exc
            raise
        try:
            self._cleanup_temps()
        except BaseException as cleanup_exc:
            if self.rollback_errors:
                cleanup_exc.add_note(f"rollback incomplete: {'; '.join(self.rollback_errors)}")
            leftover = sorted(
                str(p)
                for p in self._temp_paths
                if p not in self._keep_paths and os.path.lexists(p)
            )
            if leftover:
                cleanup_exc.add_note(
                    f"temporary file cleanup interrupted; verify leftover files: {', '.join(leftover)}"
                )
            if exc is not None:
                raise cleanup_exc from exc
            raise
        if exc is not None:
            if self.rollback_errors:
                rb_msg = f"rollback incomplete: {'; '.join(self.rollback_errors)}"
                if isinstance(exc, OSError):
                    chained = OSError(f"{exc}; {rb_msg}")
                    if self.cleanup_errors:
                        chained.add_note(
                            f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}"
                        )
                    raise chained from exc
                exc.add_note(rb_msg)
            if self.cleanup_errors:
                exc.add_note(
                    f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}"
                )
            return False
        if self.rollback_errors or self.cleanup_errors:
            parts: list[str] = []
            if self.rollback_errors:
                parts.append(f"rollback incomplete: {'; '.join(self.rollback_errors)}")
            if self.cleanup_errors:
                parts.append(f"temporary file cleanup incomplete: {'; '.join(self.cleanup_errors)}")
            raise RollbackError("; ".join(parts))
        return False


def staged_replace(
    root: Path,
    updates: Mapping[str, bytes],
    *,
    expected: Mapping[str, tuple[bytes, int, int]] | None = None,
    auto_commit: bool = True,
) -> StagedTransaction:
    """Construct a StagedTransaction without performing any file I/O."""
    return StagedTransaction(root, updates, expected=expected, auto_commit=auto_commit)


def write_outputs(root: Path, rendered: Mapping[str, bytes]) -> None:
    """Stage complete files, preserving modes and restoring outputs on failure."""
    _check_rendered(rendered)
    updates = {name: rendered[name] for name in OUTPUTS}
    with staged_replace(root, updates):
        pass
