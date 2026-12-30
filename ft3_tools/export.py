"""Deterministic V1 JSON and CSV projections from authored YAML."""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import secrets
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

from .catalog import (
    Catalog,
    TACTIC_FIELDS,
    TECHNIQUE_CSV_FIELDS,
    TECHNIQUE_JSON_FIELDS,
    read_regular_file,
)


TACTIC_JSON = "FT3_Tactics.json"
TECHNIQUE_JSON = "FT3_Techniques.json"
TACTIC_CSV = "Fraud Tools Tactics and Techniques - FT3 - Tactics.csv"
TECHNIQUE_CSV = "Fraud Tools Tactics and Techniques - FT3 - Techniques.csv"
OUTPUTS: tuple[str, ...] = (TACTIC_JSON, TECHNIQUE_JSON, TACTIC_CSV, TECHNIQUE_CSV)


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


def _read_existing_target(target: Path) -> tuple[bytes, int] | None:
    try:
        return read_regular_file(target)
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


def _stage_file(root: Path, prefix: str, data: bytes, mode: int | None, temp_paths: list[Path]) -> Path:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    create_mode = 0o666 if mode is None else 0o600
    for _ in range(64):
        candidate = root / f"{prefix}{secrets.token_hex(6)}"
        try:
            fd = os.open(candidate, flags, create_mode)
        except FileExistsError:
            continue
        try:
            temp_paths.append(candidate)
            tmp = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            if candidate not in temp_paths:
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        break
    else:
        raise OSError(f"unable to allocate unique temporary file in {root}")
    fchmod = getattr(os, "fchmod", None)
    with tmp:
        tmp.write(data)
        tmp.flush()
        if mode is not None and fchmod is not None:
            fchmod(tmp.fileno(), mode)
        os.fsync(tmp.fileno())
    return candidate


def write_outputs(root: Path, rendered: Mapping[str, bytes]) -> None:
    """Stage complete files, preserving modes and restoring outputs on failure."""
    _check_rendered(rendered)
    existing = {name: _read_existing_target(root / name) for name in OUTPUTS}
    if os.name == "nt":
        for name, prior in existing.items():
            if prior is not None and not (prior[1] & stat.S_IWRITE):
                raise OSError(f"invalid generated output target (read-only): {root / name}")
    temp_paths: list[Path] = []
    keep_paths: set[Path] = set()
    staged: dict[str, Path] = {}
    backups: dict[str, Path | None] = {}
    replaced: list[str] = []
    pending: str | None = None
    primary: BaseException | None = None
    try:
        for name in OUTPUTS:
            prior = existing[name]
            if prior is None:
                staged[name] = _stage_file(root, ".ft3-build-", rendered[name], None, temp_paths)
                backups[name] = None
            else:
                prior_bytes, mode = prior
                staged[name] = _stage_file(root, ".ft3-build-", rendered[name], mode, temp_paths)
                backups[name] = _stage_file(root, ".ft3-backup-", prior_bytes, mode, temp_paths)
        keep_paths = {path for path in backups.values() if path is not None}
        for name in OUTPUTS:
            pending = name
            os.replace(staged[name], root / name)
            replaced.append(name)
            pending = None
        keep_paths.clear()
    except BaseException as failure:
        primary = failure
        rollback_errors: list[str] = []
        keep_targets = list(replaced)
        if pending is not None and pending not in replaced:
            try:
                staged[pending].lstat()
            except FileNotFoundError:
                replaced.append(pending)
                keep_targets.append(pending)
            except OSError as error:
                keep_targets.append(pending)
                pending_backup = backups[pending]
                if pending_backup is not None:
                    rollback_errors.append(
                        f"{pending}: cannot inspect staged file: {error} (backup retained at {pending_backup})"
                    )
                else:
                    rollback_errors.append(f"{pending}: cannot inspect staged file: {error}")
        keep_paths = {backups[n] for n in keep_targets if backups[n] is not None}
        for name in reversed(replaced):
            backup_path = backups[name]
            try:
                if backup_path is None:
                    (root / name).unlink(missing_ok=True)
                else:
                    os.replace(backup_path, root / name)
                    keep_paths.discard(backup_path)
            except OSError as error:
                if backup_path is not None:
                    rollback_errors.append(f"{name}: {error} (backup retained at {backup_path})")
                else:
                    rollback_errors.append(f"{name}: {error}")
        if rollback_errors:
            if isinstance(failure, OSError):
                primary = OSError(
                    f"{failure}; rollback incomplete: {'; '.join(rollback_errors)}"
                )
                raise primary from failure
            failure.add_note(f"rollback incomplete: {'; '.join(rollback_errors)}")
        raise
    finally:
        cleanup_errors: list[str] = []
        for path in temp_paths:
            if path in keep_paths:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                cleanup_errors.append(f"{path}: {error}")
        if cleanup_errors:
            msg = f"temporary file cleanup incomplete: {'; '.join(cleanup_errors)}"
            if primary is None:
                raise OSError(msg)
            primary.add_note(msg)
