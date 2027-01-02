"""Zero-DB authoring helpers for the FT3 V1 YAML catalog (fmt, new, diff)."""

from __future__ import annotations

import io
import os
import re
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from .catalog import (
    Catalog,
    CatalogError,
    LINE_SEPARATORS,
    TECHNIQUE_JSON_FIELDS,
    _parse_date,
    canonical_json_bytes,
    load_base_snapshot,
    load_catalog,
    parse_yaml_bytes,
    read_regular_file_with_identity,
)
from .export import CommittedCleanupError, _write_fd, staged_replace

PARENT_ID_RE: re.Pattern[str] = re.compile(r"FT[0-9]{3}\Z")


def redirect_stream_to_devnull(stream: Any) -> None:
    """Redirect a broken OS-backed stream fd to devnull to prevent exit 120 on shutdown flush."""
    try:
        fd = stream.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(devnull, fd)
    except OSError:
        pass
    finally:
        try:
            os.close(devnull)
        except OSError:
            pass


def _safe_stderr_write(message: str) -> None:
    """Write a message to stderr, tolerating and neutralizing broken pipes."""
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
    except (BrokenPipeError, OSError):
        redirect_stream_to_devnull(sys.stderr)


def write_stdout_text(text: str) -> bool:
    """Write text to stdout and flush, neutralizing broken pipes. Return False on error."""
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except (BrokenPipeError, OSError) as out_err:
        redirect_stream_to_devnull(sys.stdout)
        _safe_stderr_write(f"FT3 output error: {out_err}\n")
        return False
    return True


def _write_stdout_bytes(data: bytes) -> None:
    """Deliver exact UTF-8 LF bytes to stdout via raw buffer write loop when available."""
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        view = memoryview(data)
        while view:
            written = buf.write(view)
            if written is None or written <= 0:
                raise OSError("short write on stdout")
            view = view[written:]
        buf.flush()
        return
    text = data.decode("ascii")
    sys.stdout.write(text)
    sys.stdout.flush()


def _check_no_line_separators(value: Any, label: str) -> None:
    if isinstance(value, str):
        if any(sep in value for sep in LINE_SEPARATORS):
            raise CatalogError(
                f"{label}: Unicode line separators (U+0085/U+2028/U+2029) are not allowed"
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_no_line_separators(item, f"{label}[{idx}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_no_line_separators(key, f"{label}.<key>")
            _check_no_line_separators(item, f"{label}.{key}")


def _dump_yaml_checked(expected: dict[str, Any], label: str) -> bytes:
    """Serialize YAML canonically and verify strict byte + key-order round-trip."""
    raw = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True).encode("utf-8")
    reparsed = parse_yaml_bytes(raw, label)
    if (
        not isinstance(reparsed, dict)
        or list(reparsed.keys()) != list(expected.keys())
        or reparsed != expected
    ):
        raise CatalogError(f"{label}: serialized YAML round-trip mismatch")
    _check_no_line_separators(reparsed, label)
    return raw


def _serialize_registry_dict(catalog: Catalog) -> dict[str, Any]:
    retired = sorted(
        (
            {
                "id": entry.id,
                "uuid": entry.uuid,
                "status": entry.status,
                "date": entry.date,
                "reason": entry.reason,
                "replaced_by": list(entry.replaced_by),
            }
            for entry in catalog.registry.retired_by_uuid.values()
        ),
        key=lambda e: (e["id"], e["uuid"]),
    )
    renumbered = sorted(
        (
            {
                "old_id": entry.old_id,
                "uuid": entry.uuid,
                "date": entry.date,
                "reason": entry.reason,
            }
            for entry in catalog.registry.renumbered_by_old_id.values()
        ),
        key=lambda e: (e["old_id"], e["uuid"]),
    )
    return {
        "schema_version": 1,
        "retired": retired,
        "renumbered_ids": renumbered,
    }


def fmt_catalog(root: Path, *, check: bool = False) -> int:
    """Format canonical catalog YAML and retired-uuids.json (excludes reference-exceptions.json)."""
    catalog = load_catalog(root)
    targets: dict[str, bytes] = {}
    order_expected = {
        "tactics": [row["ID"] for row in catalog.tactics],
        "techniques": [row["id"] for row in catalog.techniques],
    }
    targets["catalog/order.yaml"] = _dump_yaml_checked(order_expected, "catalog/order.yaml")
    for row in catalog.tactics:
        rel = f"catalog/tactics/{row['ID']}.yaml"
        targets[rel] = _dump_yaml_checked(dict(row), rel)
    for row in catalog.techniques:
        rel = f"catalog/techniques/{row['id']}.yaml"
        targets[rel] = _dump_yaml_checked(dict(row), rel)
    targets["catalog/retired-uuids.json"] = canonical_json_bytes(_serialize_registry_dict(catalog))

    updates: dict[str, bytes] = {}
    expected: dict[str, tuple[bytes, int, int]] = {}
    for rel, canonical in targets.items():
        current, _mode, dev, ino = read_regular_file_with_identity(root / rel)
        if current != canonical:
            updates[rel] = canonical
            expected[rel] = (current, dev, ino)

    if not updates:
        return 0
    if check:
        _safe_stderr_write(
            "non-canonical catalog files: " + ", ".join(sorted(updates)) + "\n"
        )
        return 3
    with staged_replace(root, updates, expected=expected):
        pass
    return 0


def _all_reserved_ids(catalog: Catalog) -> set[str]:
    ids = {row["id"] for row in catalog.techniques}
    ids.update(entry.id for entry in catalog.registry.retired_by_uuid.values())
    ids.update(entry.old_id for entry in catalog.registry.renumbered_by_old_id.values())
    return ids


def _all_reserved_uuids(catalog: Catalog) -> set[str]:
    uuids = {row["uuid"] for row in catalog.techniques}
    uuids.update(catalog.registry.retired_by_uuid.keys())
    uuids.update(entry.uuid for entry in catalog.registry.renumbered_by_old_id.values())
    return uuids


def _allocate_technique_id(catalog: Catalog, parent: str | None) -> str:
    reserved = _all_reserved_ids(catalog)
    if parent is None:
        # Include sub-technique prefixes per plan so a top-level ID cannot collide with a reserved child prefix.
        max_num = max((int(tid[2:5]) for tid in reserved), default=0)
        nxt = max_num + 1
        if nxt > 999:
            raise CatalogError("top-level technique ID space exhausted (> FT999)")
        return f"FT{nxt:03d}"
    prefix = f"{parent}."
    child_nums = [int(tid.split(".")[1]) for tid in reserved if tid.startswith(prefix)]
    nxt = max(child_nums, default=0) + 1
    if nxt > 999:
        raise CatalogError(f"sub-technique ID space exhausted under {parent} (> {parent}.999)")
    return f"{parent}.{nxt:03d}"


def _insert_order_id(techniques: list[str], new_id: str, parent: str | None) -> list[str]:
    updated = list(techniques)
    if parent is None:
        updated.append(new_id)
        return updated
    prefix = f"{parent}."
    child_indices = [idx for idx, tid in enumerate(updated) if tid.startswith(prefix)]
    if child_indices:
        insert_at = max(child_indices) + 1
    else:
        insert_at = updated.index(parent) + 1
    updated.insert(insert_at, new_id)
    return updated


def new_technique(
    root: Path,
    *,
    name: str,
    tactic: str,
    description: str,
    parent: str | None = None,
    detection: str = "",
    edit_date: str | None = None,
) -> int:
    """Create a new technique or sub-technique YAML and update catalog/order.yaml atomically."""
    catalog = load_catalog(root)
    if not name or name != name.strip():
        raise CatalogError("name must be non-empty and trimmed")
    if not description or not description.strip():
        raise CatalogError("description must be non-empty")
    for label, val in (("name", name), ("description", description), ("detection", detection)):
        _check_no_line_separators(val, label)
    tactic_names = {row["name"] for row in catalog.tactics}
    if tactic not in tactic_names:
        raise CatalogError(f"unknown tactic: {tactic!r}")
    effective_date = date.today().strftime("%m/%d/%Y") if edit_date is None else edit_date
    _parse_date("new", "date", effective_date)

    if parent is not None:
        if not PARENT_ID_RE.fullmatch(parent):
            raise CatalogError(f"invalid parent ID (expected FT###): {parent!r}")
        active_top = {row["id"] for row in catalog.techniques if "." not in row["id"]}
        if parent not in active_top:
            raise CatalogError(f"parent technique {parent!r} is not an active top-level technique")

    new_id = _allocate_technique_id(catalog, parent)
    used_uuids = _all_reserved_uuids(catalog)
    new_uuid = str(uuid.uuid4())
    while new_uuid in used_uuids:
        new_uuid = str(uuid.uuid4())

    record: dict[str, str] = {
        "id": new_id,
        "stix_id": f"attack-pattern--{new_uuid}",
        "uuid": new_uuid,
        "name": name,
        "description": description,
        "url": "",
        "created": effective_date,
        "last_modified": effective_date,
        "domain": "ft3",
        "version": "V.1",
        "tactics": tactic,
        "detection": detection,
        "data sources": "",
        "is_sub-technique": "TRUE" if parent is not None else "FALSE",
        "sub-technique of": parent if parent is not None else "",
        "defenses_bypassed": "",
        "contributors": "",
        "permissions_required": "",
        "supports_remote": "",
        "system_requirements": "",
        "impact_type": "",
        "effective_permissions": "",
        "relationship_citations": "",
    }
    if tuple(record.keys()) != TECHNIQUE_JSON_FIELDS:
        raise CatalogError(f"new technique record fields do not match TECHNIQUE_JSON_FIELDS for {new_id}")

    rel_yaml = f"catalog/techniques/{new_id}.yaml"
    new_yaml_path = root / rel_yaml
    raw_yaml = _dump_yaml_checked(record, rel_yaml)

    order_path = root / "catalog/order.yaml"
    old_order_bytes, _mode, old_dev, old_ino = read_regular_file_with_identity(order_path)
    order_expected = {
        "tactics": [row["ID"] for row in catalog.tactics],
        "techniques": _insert_order_id([row["id"] for row in catalog.techniques], new_id, parent),
    }
    new_order_bytes = _dump_yaml_checked(order_expected, "catalog/order.yaml")

    tx = staged_replace(
        root,
        {"catalog/order.yaml": new_order_bytes},
        expected={"catalog/order.yaml": (old_order_bytes, old_dev, old_ino)},
        auto_commit=False,
    )
    fd: int | None = None
    yaml_opened = False
    created_inode: tuple[int, int] | None = None
    try:
        with tx:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            write_exc: BaseException | None = None
            fd = os.open(new_yaml_path, flags, 0o666)
            yaml_opened = True
            try:
                st = os.fstat(fd)
                created_inode = (st.st_dev, st.st_ino)
                _write_fd(fd, raw_yaml)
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
                        write_exc.add_note(f"close failed for {new_yaml_path}: {close_err}")
                    else:
                        raise
            load_catalog(root)
            tx.commit()
    except BaseException as exc:
        if not tx.committed:
            if created_inode is not None:
                if tx.all_restored:
                    try:
                        st_cur = os.lstat(new_yaml_path)
                        if (st_cur.st_dev, st_cur.st_ino) == created_inode:
                            new_yaml_path.unlink()
                        else:
                            exc.add_note(
                                f"created YAML inode mismatch; retained for manual review: {new_yaml_path}"
                            )
                    except FileNotFoundError:
                        pass
                    except OSError as rm_err:
                        exc.add_note(
                            f"failed to remove created YAML ({rm_err}); remove manually: {new_yaml_path}"
                        )
                else:
                    exc.add_note(
                        f"order.yaml rollback incomplete; both created YAML ({new_yaml_path}) and backup retained"
                    )
            elif yaml_opened:
                exc.add_note(
                    f"uncertain created YAML state (fstat did not complete); inspect manually: {new_yaml_path}"
                )
            raise

        # Post-commit errors must never roll back or unlink committed files.
        if isinstance(exc, CommittedCleanupError):
            _safe_stderr_write(f"committed {new_id} with cleanup warning: {exc}\n")
            return 1
        if isinstance(exc, KeyboardInterrupt):
            exc.add_note(f"committed {new_id} with cleanup warning")
            raise
        raise

    # Final stdout reporting is guarded as post-commit so broken pipes return exit 1 (not 120).
    try:
        sys.stdout.write(
            f"created {new_id}\n"
            f"path: {rel_yaml}\n"
            f"uuid: {new_uuid}\n"
            f"stix_id: attack-pattern--{new_uuid}\n"
            "run: python -m ft3_tools build\n"
        )
        sys.stdout.flush()
    except KeyboardInterrupt as exc:
        exc.add_note(f"committed {new_id}; output interrupted")
        raise
    except (BrokenPipeError, OSError) as out_err:
        redirect_stream_to_devnull(sys.stdout)
        _safe_stderr_write(f"committed {new_id} (output warning): {out_err}\n")
        return 1
    return 0


def build_diff_payload(
    *,
    base_ref: str | None,
    base_commit: str | None,
    base_rows_by_uuid: dict[str, dict[str, str]] | None,
    base_by_id: dict[str, str] | None,
    base_retired: dict[str, Any] | None,
    base_renumbered: dict[str, Any] | None,
    current: Catalog,
    initial_release: bool = False,
) -> dict[str, Any]:
    """Build the unified schema_version=1 technique diff payload."""
    curr_rows_by_uuid = {row["uuid"]: dict(row) for row in current.techniques}
    curr_ret = current.registry.retired_by_uuid
    curr_ren = current.registry.renumbered_by_old_id

    if initial_release:
        added = sorted(
            ({"id": row["id"], "uuid": row["uuid"], "name": row["name"]} for row in current.techniques),
            key=lambda e: (e["id"], e["uuid"]),
        )
        retired_added = sorted(
            (
                {
                    "id": e.id, "uuid": e.uuid, "status": e.status,
                    "date": e.date, "reason": e.reason, "replaced_by": list(e.replaced_by),
                }
                for e in curr_ret.values()
            ),
            key=lambda e: (e["id"], e["uuid"]),
        )
        renum_added = sorted(
            (
                {"old_id": e.old_id, "uuid": e.uuid, "date": e.date, "reason": e.reason}
                for e in curr_ren.values()
            ),
            key=lambda e: (e["old_id"], e["uuid"]),
        )
        return {
            "schema_version": 1,
            "initial_release": True,
            "base_ref": None,
            "base_commit": None,
            "added": added,
            "retired": [],
            "renumbered": [],
            "renamed": [],
            "modified": [],
            "retired_entries_added": retired_added,
            "renumbered_id_entries_added": renum_added,
        }

    if (
        base_rows_by_uuid is None
        or base_by_id is None
        or base_retired is None
        or base_renumbered is None
    ):
        raise CatalogError("non-initial diff requires all baseline snapshot fields")

    # Enforce append-only registry check before emitting additions.
    for value_uuid, base_entry in sorted(base_retired.items()):
        if curr_ret.get(value_uuid) != base_entry:
            raise CatalogError(
                f"non-append-only registry: retired entry {value_uuid} ({base_entry.id}) was modified or removed"
            )
    for old_id, base_entry in sorted(base_renumbered.items()):
        if curr_ren.get(old_id) != base_entry:
            raise CatalogError(
                f"non-append-only registry: renumbered_ids entry {old_id} was modified or removed"
            )

    added: list[dict[str, str]] = []
    retired: list[dict[str, Any]] = []
    renumbered: list[dict[str, str]] = []
    renamed: list[dict[str, str]] = []
    modified: list[dict[str, Any]] = []

    for u, curr_row in curr_rows_by_uuid.items():
        if u not in base_rows_by_uuid:
            added.append({"id": curr_row["id"], "uuid": u, "name": curr_row["name"]})
            continue
        base_row = base_rows_by_uuid[u]
        if base_row["id"] != curr_row["id"]:
            renumbered.append({"uuid": u, "from_id": base_row["id"], "to_id": curr_row["id"]})
        if base_row["name"] != curr_row["name"]:
            renamed.append(
                {"uuid": u, "id": curr_row["id"], "from_name": base_row["name"], "to_name": curr_row["name"]}
            )
        changed = sorted(
            field for field in TECHNIQUE_JSON_FIELDS
            if field not in ("id", "name", "uuid") and base_row[field] != curr_row[field]
        )
        if changed:
            modified.append({"uuid": u, "id": curr_row["id"], "changed_fields": changed})

    for u, base_row in base_rows_by_uuid.items():
        if u in curr_rows_by_uuid:
            continue
        reg_entry = curr_ret.get(u)
        if reg_entry is not None:
            retired.append(
                {
                    "id": base_row["id"],
                    "uuid": u,
                    "retired_id": reg_entry.id,
                    "status": reg_entry.status,
                    "replaced_by": list(reg_entry.replaced_by),
                }
            )
        else:
            retired.append(
                {
                    "id": base_row["id"],
                    "uuid": u,
                    "retired_id": None,
                    "status": "unrecorded",
                    "replaced_by": [],
                }
            )

    retired_added = sorted(
        (
            {
                "id": e.id, "uuid": e.uuid, "status": e.status,
                "date": e.date, "reason": e.reason, "replaced_by": list(e.replaced_by),
            }
            for u, e in curr_ret.items()
            if u not in base_retired
        ),
        key=lambda e: (e["id"], e["uuid"]),
    )
    renum_added = sorted(
        (
            {"old_id": e.old_id, "uuid": e.uuid, "date": e.date, "reason": e.reason}
            for old_id, e in curr_ren.items()
            if old_id not in base_renumbered
        ),
        key=lambda e: (e["old_id"], e["uuid"]),
    )

    return {
        "schema_version": 1,
        "initial_release": False,
        "base_ref": base_ref,
        "base_commit": base_commit,
        "added": sorted(added, key=lambda e: (e["id"], e["uuid"])),
        "retired": sorted(retired, key=lambda e: (e["id"], e["uuid"])),
        "renumbered": sorted(renumbered, key=lambda e: (e["to_id"], e["uuid"])),
        "renamed": sorted(renamed, key=lambda e: (e["id"], e["uuid"])),
        "modified": sorted(modified, key=lambda e: (e["id"], e["uuid"])),
        "retired_entries_added": retired_added,
        "renumbered_id_entries_added": renum_added,
    }


def _escape_md(text: str) -> str:
    """Collapse whitespace/newlines and escape Markdown, HTML, @mentions, and #refs."""
    collapsed = re.sub(r"\s+", " ", text).strip()
    out: list[str] = []
    for ch in collapsed:
        if ch in "\\`|<>[]*_@#":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _code_span(value: str) -> str:
    """Render an identifier safely as an inline code span."""
    cleaned = re.sub(r"\s+", " ", value).strip()
    ticks = 1
    while "`" * ticks in cleaned:
        ticks += 1
    fence = "`" * ticks
    pad = " " if cleaned.startswith("`") or cleaned.endswith("`") else ""
    return f"{fence}{pad}{cleaned}{pad}{fence}"


def render_diff_markdown(payload: dict[str, Any]) -> str:
    """Render a schema_version=1 technique diff payload as deterministic UTF-8 LF Markdown."""
    lines: list[str] = ["## Catalog Changes", ""]
    if payload.get("initial_release"):
        lines.append("**Baseline:** Initial release")
    else:
        base_ref = str(payload.get("base_ref") or "")
        base_commit = str(payload.get("base_commit") or "")
        lines.append(f"**Baseline:** {_code_span(base_ref)} ({_code_span(base_commit)})")
    lines.append("")

    added = payload.get("added", [])
    renamed = payload.get("renamed", [])
    renumbered = payload.get("renumbered", [])
    modified = payload.get("modified", [])
    retired = payload.get("retired", [])
    retired_entries_added = payload.get("retired_entries_added", [])
    renumbered_id_entries_added = payload.get("renumbered_id_entries_added", [])

    if not any((added, renamed, renumbered, modified, retired, retired_entries_added, renumbered_id_entries_added)):
        lines.append("No technique or registry changes.")
        return "\n".join(lines) + "\n"

    if added:
        lines.append(f"### Added ({len(added)})")
        lines.append("")
        for entry in added:
            lines.append(
                f"- {_code_span(entry['id'])} — {_escape_md(entry['name'])} ({_code_span(entry['uuid'])})"
            )
        lines.append("")

    if renamed:
        lines.append(f"### Renamed ({len(renamed)})")
        lines.append("")
        for entry in renamed:
            lines.append(
                f"- {_code_span(entry['id'])} ({_code_span(entry['uuid'])}): "
                f"{_escape_md(entry['from_name'])} -> {_escape_md(entry['to_name'])}"
            )
        lines.append("")

    if renumbered:
        lines.append(f"### Renumbered ({len(renumbered)})")
        lines.append("")
        for entry in renumbered:
            lines.append(
                f"- {_code_span(entry['from_id'])} -> {_code_span(entry['to_id'])} "
                f"({_code_span(entry['uuid'])})"
            )
        lines.append("")

    if modified:
        lines.append(f"### Modified ({len(modified)})")
        lines.append("")
        for entry in modified:
            fields = ", ".join(_code_span(f) for f in entry["changed_fields"])
            lines.append(f"- {_code_span(entry['id'])} ({_code_span(entry['uuid'])}): {fields}")
        lines.append("")

    if retired:
        lines.append(f"### Retired / Revoked ({len(retired)})")
        lines.append("")
        for entry in retired:
            status = _escape_md(str(entry["status"]))
            ret_id = entry.get("retired_id")
            ret_label = f", registry id {_code_span(ret_id)}" if ret_id is not None else ""
            repl = entry.get("replaced_by") or []
            repl_label = (
                f", replaced by {', '.join(_code_span(r) for r in repl)}" if repl else ""
            )
            lines.append(
                f"- {_code_span(entry['id'])} ({_code_span(entry['uuid'])}): "
                f"{status}{ret_label}{repl_label}"
            )
        lines.append("")

    if retired_entries_added:
        lines.append(f"### Registry: Retired Entries Added ({len(retired_entries_added)})")
        lines.append("")
        for entry in retired_entries_added:
            repl = entry.get("replaced_by") or []
            repl_label = (
                f", replaced by {', '.join(_code_span(r) for r in repl)}" if repl else ""
            )
            lines.append(
                f"- {_code_span(entry['id'])} ({_code_span(entry['uuid'])}): "
                f"{_escape_md(entry['status'])} on {_code_span(entry['date'])}{repl_label} — "
                f"{_escape_md(entry['reason'])}"
            )
        lines.append("")

    if renumbered_id_entries_added:
        lines.append(f"### Registry: Renumbered ID Entries Added ({len(renumbered_id_entries_added)})")
        lines.append("")
        for entry in renumbered_id_entries_added:
            lines.append(
                f"- {_code_span(entry['old_id'])} ({_code_span(entry['uuid'])}) "
                f"on {_code_span(entry['date'])} — {_escape_md(entry['reason'])}"
            )
        lines.append("")

    return "\n".join(lines).rstrip("\n") + "\n"


def diff_catalog(
    root: Path,
    base_ref: str,
    *,
    as_json: bool = False,
    as_markdown: bool = False,
    allow_missing_registry: bool = False,
) -> int:
    """Compare current techniques and registry against a Git baseline ref."""
    if as_json and as_markdown:
        raise CatalogError("--json and --markdown are mutually exclusive")
    base = load_base_snapshot(root, base_ref, allow_missing_registry=allow_missing_registry)
    current = load_catalog(root)
    payload = build_diff_payload(
        base_ref=base_ref,
        base_commit=base.commit,
        base_rows_by_uuid={u: dict(row) for u, row in base.rows_by_uuid.items()},
        base_by_id=dict(base.by_id),
        base_retired=dict(base.registry.retired_by_uuid),
        base_renumbered=dict(base.registry.renumbered_by_old_id),
        current=current,
        initial_release=False,
    )
    if as_json:
        try:
            _write_stdout_bytes(canonical_json_bytes(payload))
        except (BrokenPipeError, OSError) as out_err:
            redirect_stream_to_devnull(sys.stdout)
            _safe_stderr_write(f"FT3 diff output error: {out_err}\n")
            return 1
        return 0
    if as_markdown:
        return 0 if write_stdout_text(render_diff_markdown(payload)) else 1
    lines = [
        f"base: {base_ref} ({base.commit})",
        f"added: {len(payload['added'])}",
        f"retired: {len(payload['retired'])}",
        f"renumbered: {len(payload['renumbered'])}",
        f"renamed: {len(payload['renamed'])}",
        f"modified: {len(payload['modified'])}",
        f"retired_entries_added: {len(payload['retired_entries_added'])}",
        f"renumbered_id_entries_added: {len(payload['renumbered_id_entries_added'])}",
    ]
    try:
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
    except (BrokenPipeError, OSError) as out_err:
        redirect_stream_to_devnull(sys.stdout)
        _safe_stderr_write(f"FT3 diff output error: {out_err}\n")
        return 1
    return 0
