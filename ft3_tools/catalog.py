"""Load and validate the authored FT3 V1 YAML catalog."""

from __future__ import annotations

import errno
import functools
import json
import os
import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node


TACTIC_FIELDS: tuple[str, ...] = (
    "ID", "stix_id", "name", "description", "url", "created", "last_modified",
    "domain", "version",
)
TECHNIQUE_JSON_FIELDS: tuple[str, ...] = (
    "id", "stix_id", "uuid", "name", "description", "url", "created",
    "last_modified", "domain", "version", "tactics", "detection", "data sources",
    "is_sub-technique", "sub-technique of", "defenses_bypassed", "contributors",
    "permissions_required", "supports_remote", "system_requirements",
    "impact_type", "effective_permissions", "relationship_citations",
)
TECHNIQUE_CSV_FIELDS: tuple[str, ...] = tuple(
    field for field in TECHNIQUE_JSON_FIELDS if field != "uuid"
) + ("uuid",)

TACTIC_ID: re.Pattern[str] = re.compile(r"FTA[0-9]{3}\Z")
TECHNIQUE_ID: re.Pattern[str] = re.compile(r"FT[0-9]{3}(?:\.[0-9]{3})?\Z")
DATE_RE: re.Pattern[str] = re.compile(r"(?:0[1-9]|1[0-2])/(?:0[1-9]|[12][0-9]|3[01])/[0-9]{4}\Z")
UUID4_RE: re.Pattern[str] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)
SHA_RE: re.Pattern[str] = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
REFERENCE_KEYS: tuple[str, ...] = ("rule", "id", "field", "value")
REGISTRY_KEYS: tuple[str, ...] = ("schema_version", "retired", "renumbered_ids")
RETIRED_KEYS: tuple[str, ...] = ("id", "uuid", "status", "date", "reason", "replaced_by")
RENUMBERED_KEYS: tuple[str, ...] = ("old_id", "uuid", "date", "reason")
RETIRED_STATUSES: tuple[str, ...] = ("deprecated", "revoked")
ASCII_WHITESPACE = " \t\n\r\f\v"
LINE_SEPARATORS: tuple[str, ...] = ("\u0085", "\u2028", "\u2029")
_LINE_SEPARATOR_BYTES: tuple[bytes, ...] = (b"\xc2\x85", b"\xe2\x80\xa8", b"\xe2\x80\xa9")
FORMULA_PREFIXES: tuple[str, ...] = (
    "=", "+", "-", "@", "\t", "\n", "\r", "\uff1d", "\uff0b", "\uff0d", "\uff20",
)


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize JSON canonically as UTF-8 LF bytes with trailing newline."""
    return (json.dumps(obj, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


class CatalogError(ValueError):
    """Invalid authored catalog or policy."""


class StrictLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects anchors, aliases, tags, merges, and duplicate keys."""

    def compose_node(self, parent: Node | None, index: int | Node | None) -> Node | None:
        event = self.peek_event()
        if isinstance(event, AliasEvent) or getattr(event, "anchor", None):
            raise CatalogError("YAML anchors and aliases are not allowed")
        if getattr(event, "tag", None) is not None:
            raise CatalogError("explicit YAML tags are not allowed")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise CatalogError("YAML merge keys are not allowed")
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise CatalogError("YAML mapping keys must be strings")
            if key in result:
                raise CatalogError(f"duplicate key: {key}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


@dataclass(frozen=True)
class RetiredEntry:
    id: str
    uuid: str
    status: str
    date: str
    reason: str
    replaced_by: tuple[str, ...]


@dataclass(frozen=True)
class RenumberedIdEntry:
    old_id: str
    uuid: str
    date: str
    reason: str


@dataclass(frozen=True)
class Registry:
    retired_by_uuid: Mapping[str, RetiredEntry]
    renumbered_by_old_id: Mapping[str, RenumberedIdEntry]


@dataclass(frozen=True)
class Catalog:
    tactics: tuple[Mapping[str, str], ...]
    techniques: tuple[Mapping[str, str], ...]
    reference_findings: tuple[Mapping[str, str], ...]
    registry: Registry


@dataclass(frozen=True)
class BaseSnapshot:
    commit: str
    rows_by_uuid: Mapping[str, Mapping[str, str]]
    by_id: Mapping[str, str]
    registry: Registry


def read_regular_file_with_identity(path: Path) -> tuple[bytes, int, int, int]:
    """Read a regular non-symlink file safely, returning (bytes, mode, st_dev, st_ino)."""
    if hasattr(os, "O_NOFOLLOW"):
        flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "not a regular file", str(path))
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            return stream.read(), stat.S_IMODE(st.st_mode), st.st_dev, st.st_ino
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "symlink not allowed", str(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    with path.open("rb") as stream:
        st2 = os.fstat(stream.fileno())
        if not stat.S_ISREG(st2.st_mode) or (st.st_dev, st.st_ino) != (st2.st_dev, st2.st_ino):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return stream.read(), stat.S_IMODE(st2.st_mode), st2.st_dev, st2.st_ino


def read_regular_file(path: Path) -> tuple[bytes, int]:
    """Read a regular non-symlink file safely, returning (bytes, mode)."""
    data, mode, _, _ = read_regular_file_with_identity(path)
    return data, mode


def _read_catalog_bytes(path: Path) -> bytes:
    try:
        return read_regular_file(path)[0]
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise CatalogError(f"{path}: catalog symlink is not allowed") from exc
        if exc.errno in (errno.EISDIR, errno.EINVAL):
            raise CatalogError(f"{path}: catalog path must be a regular file") from exc
        raise CatalogError(f"{path}: cannot read file: {exc}") from exc


def parse_yaml_bytes(raw: bytes, source: str) -> Any:
    """Validate raw UTF-8 YAML bytes (no BOM, CR, or Unicode line separators) and parse strictly."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CatalogError(f"{source}: UTF-8 BOM is not allowed in YAML")
    if b"\r" in raw:
        raise CatalogError(f"{source}: CR/CRLF line endings are not allowed in YAML")
    if any(seq in raw for seq in _LINE_SEPARATOR_BYTES):
        raise CatalogError(f"{source}: Unicode line separators (U+0085/U+2028/U+2029) are not allowed in YAML")
    try:
        return yaml.load(raw.decode("utf-8"), Loader=StrictLoader)
    except CatalogError as exc:
        raise CatalogError(f"{source}: {exc}") from exc
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
        raise CatalogError(f"{source}: cannot read YAML: {exc}") from exc


def _load_yaml(path: Path) -> Any:
    return parse_yaml_bytes(_read_catalog_bytes(path), str(path))


def _require_catalog_dir(path: Path) -> None:
    try:
        st = path.lstat()
    except OSError as exc:
        raise CatalogError(f"{path}: cannot inspect catalog directory: {exc}") from exc
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    is_junction = (
        mount_point_tag is not None
        and getattr(st, "st_reparse_tag", 0) == mount_point_tag
    )
    if stat.S_ISLNK(st.st_mode) or is_junction:
        raise CatalogError(f"{path}: catalog symlink is not allowed")
    if not stat.S_ISDIR(st.st_mode):
        raise CatalogError(f"{path}: catalog path must be a directory")


def _order(root: Path) -> dict[str, list[str]]:
    order = _load_yaml(root / "catalog/order.yaml")
    if not isinstance(order, dict) or set(order) != {"tactics", "techniques"}:
        raise CatalogError("order manifest must contain tactics and techniques lists")
    for kind, pattern in (("tactics", TACTIC_ID), ("techniques", TECHNIQUE_ID)):
        ids = order[kind]
        if (
            not isinstance(ids, list)
            or not all(isinstance(v, str) and pattern.fullmatch(v) for v in ids)
            or len(ids) != len(set(ids))
        ):
            raise CatalogError(f"order manifest has invalid or duplicate {kind} IDs")
    return order


def _validate_record_mapping(
    source: str,
    record: Any,
    fields: tuple[str, ...],
) -> dict[str, str]:
    if not isinstance(record, dict):
        raise CatalogError(f"{source}: record must be a mapping")
    missing = set(fields) - set(record)
    unknown = set(record) - set(fields)
    if unknown:
        raise CatalogError(f"{source}: unknown fields: {', '.join(sorted(unknown))}")
    if missing:
        raise CatalogError(f"{source}: missing fields: {', '.join(sorted(missing))}")
    result: dict[str, str] = {}
    for field in fields:
        value = record[field]
        if not isinstance(value, str):
            raise CatalogError(f"{source}: {field} must be a string")
        if "\r" in value or "\x00" in value:
            raise CatalogError(f"{source}: {field} contains disallowed control characters")
        if any(sep in value for sep in LINE_SEPARATORS):
            raise CatalogError(
                f"{source}: {field} contains disallowed Unicode line separator (U+0085/U+2028/U+2029)"
            )
        if value.startswith(FORMULA_PREFIXES):
            raise CatalogError(f"{source}: {field} must not start with a spreadsheet formula prefix")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CatalogError(f"{source}: {field} must be valid UTF-8") from exc
        result[field] = value
    return result


def _records(
    root: Path,
    kind: str,
    ids: list[str],
    fields: tuple[str, ...],
) -> tuple[Mapping[str, str], ...]:
    directory = root / "catalog" / kind
    _require_catalog_dir(directory)
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise CatalogError(f"{directory}: cannot list catalog directory: {exc}") from exc
    actual: set[str] = set()
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError as exc:
            raise CatalogError(f"{entry}: cannot inspect catalog entry: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise CatalogError(f"{entry}: catalog symlink is not allowed")
        if entry.name == ".DS_Store" and stat.S_ISREG(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            raise CatalogError(f"{entry}: unexpected non-regular entry in catalog directory")
        if entry.suffix != ".yaml":
            raise CatalogError(f"{entry}: unexpected non-YAML file in catalog directory")
        actual.add(entry.stem)
    if actual != set(ids):
        raise CatalogError(f"order manifest does not match {kind} files")
    key = "ID" if kind == "tactics" else "id"
    result: list[Mapping[str, str]] = []
    for record_id in ids:
        path = directory / f"{record_id}.yaml"
        validated = _validate_record_mapping(str(path), _load_yaml(path), fields)
        if validated[key] != record_id:
            raise CatalogError(f"{path}: {key} must match filename")
        result.append(MappingProxyType(validated))
    return tuple(result)


def _parse_date(record_id: str, field: str, value: str) -> date:
    if not DATE_RE.fullmatch(value):
        raise CatalogError(f"{record_id}: {field} must use MM/DD/YYYY format: {value!r}")
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError as exc:
        raise CatalogError(f"{record_id}: invalid {field} date: {value}") from exc


def _validate_reason(source: str, label: str, value: Any) -> str:
    if not isinstance(value, str):
        raise CatalogError(f"{source}: {label} must be a string")
    if not value or value != value.strip(ASCII_WHITESPACE):
        raise CatalogError(f"{source}: {label} must be non-empty and trimmed")
    if "\x00" in value or value.splitlines() != [value]:
        raise CatalogError(f"{source}: {label} must be a single line without line breaks or NUL")
    if value.startswith(FORMULA_PREFIXES):
        raise CatalogError(f"{source}: {label} must not start with a spreadsheet formula prefix")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CatalogError(f"{source}: {label} must be valid UTF-8") from exc
    return value


def _validate_common(record_id: str, row: Mapping[str, str]) -> None:
    if row["domain"] != "ft3":
        raise CatalogError(f"{record_id}: domain must be ft3")
    if row["version"] != "V.1":
        raise CatalogError(f"{record_id}: version must be V.1")
    name = row["name"]
    if not name or name != name.strip():
        raise CatalogError(f"{record_id}: name must be non-empty and trimmed")
    if not row["description"].strip():
        raise CatalogError(f"{record_id}: description must be non-empty")
    created_date = _parse_date(record_id, "created", row["created"])
    modified_date = _parse_date(record_id, "last_modified", row["last_modified"])
    if created_date > modified_date:
        raise CatalogError(
            f"{record_id}: created ({row['created']}) must not be after "
            f"last_modified ({row['last_modified']})"
        )


def _finding(rule: str, record_id: str, field: str, value: str) -> Mapping[str, str]:
    return MappingProxyType({"rule": rule, "id": record_id, "field": field, "value": value})


def _finding_key(finding: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(finding[key] for key in REFERENCE_KEYS)


def _validate_technique_rows(
    techniques: Sequence[Mapping[str, str]],
    *,
    tactic_names: set[str] | None,
) -> tuple[Mapping[str, str], ...]:
    seen_ids: set[str] = set()
    seen_uuids: set[str] = set()
    top_level_ids: set[str] = set()
    for row in techniques:
        record_id = row["id"]
        if not TECHNIQUE_ID.fullmatch(record_id):
            raise CatalogError(f"{record_id}: invalid technique ID")
        if record_id in seen_ids:
            raise CatalogError(f"{record_id}: duplicate technique ID")
        seen_ids.add(record_id)
        if "." not in record_id:
            top_level_ids.add(record_id)
    findings: list[Mapping[str, str]] = []
    for row in techniques:
        record_id = row["id"]
        _validate_common(record_id, row)
        value_uuid = row["uuid"]
        if not UUID4_RE.fullmatch(value_uuid):
            raise CatalogError(f"{record_id}: uuid must be a canonical lowercase UUIDv4")
        if value_uuid in seen_uuids:
            raise CatalogError(f"{record_id}: duplicate uuid: {value_uuid}")
        seen_uuids.add(value_uuid)
        expected_stix = f"attack-pattern--{value_uuid}"
        if row["stix_id"] != expected_stix:
            raise CatalogError(f"{record_id}: stix_id must be {expected_stix}")
        is_child = "." in record_id
        expected_flag = "TRUE" if is_child else "FALSE"
        if row["is_sub-technique"] != expected_flag:
            raise CatalogError(f"{record_id}: is_sub-technique must be {expected_flag}")
        if tactic_names is not None and row["tactics"] not in tactic_names:
            findings.append(_finding("unknown-tactic", record_id, "tactics", row["tactics"]))
        parent = row["sub-technique of"]
        if not is_child:
            if parent:
                raise CatalogError(f"{record_id}: unexpected-parent: {parent!r}")
        elif not parent:
            raise CatalogError(f"{record_id}: missing-parent")
        elif parent not in top_level_ids:
            raise CatalogError(f"{record_id}: unknown-parent: {parent!r}")
        elif parent != record_id.split(".")[0]:
            raise CatalogError(f"{record_id}: parent-prefix-mismatch: {parent!r}")
    return tuple(sorted(findings, key=_finding_key))


def _reference_findings(
    tactics: tuple[Mapping[str, str], ...],
    techniques: tuple[Mapping[str, str], ...],
) -> tuple[Mapping[str, str], ...]:
    tactic_names = {row["name"] for row in tactics}
    if len(tactic_names) != len(tactics):
        raise CatalogError("tactic names must be unique")
    for row in tactics:
        _validate_common(row["ID"], row)
        if row["stix_id"] != "":
            raise CatalogError(f"{row['ID']}: tactic stix_id must be empty")
    return _validate_technique_rows(techniques, tactic_names=tactic_names)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CatalogError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise CatalogError(f"invalid JSON constant: {token}")


def _parse_json_strict(raw: bytes, source: str, label: str, *, reject_bom: bool = False) -> Any:
    if reject_bom and raw.startswith(b"\xef\xbb\xbf"):
        raise CatalogError(f"{source}: UTF-8 BOM is not allowed in {label}")
    if b"\r" in raw:
        raise CatalogError(f"{source}: CR/CRLF line endings are not allowed in {label}")
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except CatalogError as exc:
        raise CatalogError(f"{source}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise CatalogError(f"{source}: cannot read {label}: {exc}") from exc


def _expected_findings(root: Path) -> tuple[Mapping[str, str], ...]:
    path = root / "catalog/reference-exceptions.json"
    raw = _read_catalog_bytes(path)
    policy = _parse_json_strict(raw, str(path), "reference exceptions")
    if (
        not isinstance(policy, dict)
        or set(policy) != {"schema_version", "findings"}
        or type(policy["schema_version"]) is not int
        or policy["schema_version"] != 1
    ):
        raise CatalogError(f"{path}: invalid reference exception policy")
    findings = policy["findings"]
    if not isinstance(findings, list) or any(
        not isinstance(item, dict)
        or set(item) != set(REFERENCE_KEYS)
        or not all(isinstance(item[key], str) for key in REFERENCE_KEYS)
        for item in findings
    ):
        raise CatalogError(f"{path}: invalid reference findings")
    wrapped = [_finding(item["rule"], item["id"], item["field"], item["value"]) for item in findings]
    keys = [_finding_key(item) for item in wrapped]
    if len(keys) != len(set(keys)):
        raise CatalogError(f"{path}: duplicate reference findings")
    return tuple(sorted(wrapped, key=_finding_key))


def _parse_retired_uuids(raw: bytes, source: str) -> Registry:
    data = _parse_json_strict(raw, source, "retired UUID registry", reject_bom=True)
    if (
        not isinstance(data, dict)
        or tuple(data.keys()) != REGISTRY_KEYS
        or type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or not isinstance(data["retired"], list)
        or not isinstance(data["renumbered_ids"], list)
    ):
        raise CatalogError(f"{source}: invalid retired UUID registry")
    retired_by_uuid: dict[str, RetiredEntry] = {}
    seen_retired_ids: set[str] = set()
    prev_retired_key: tuple[str, str] | None = None
    for item in data["retired"]:
        if not isinstance(item, dict) or tuple(item.keys()) != RETIRED_KEYS:
            raise CatalogError(f"{source}: invalid retired entry keys")
        entry_id = item["id"]
        entry_uuid = item["uuid"]
        status = item["status"]
        entry_date = item["date"]
        if not isinstance(entry_id, str) or not TECHNIQUE_ID.fullmatch(entry_id):
            raise CatalogError(f"{source}: invalid retired technique ID: {entry_id!r}")
        if not isinstance(entry_uuid, str) or not UUID4_RE.fullmatch(entry_uuid):
            raise CatalogError(f"{source}: invalid retired UUIDv4: {entry_uuid!r}")
        if status not in RETIRED_STATUSES:
            raise CatalogError(f"{source}: invalid retired status: {status!r}")
        if not isinstance(entry_date, str):
            raise CatalogError(f"{source}: retired date must be a string")
        _parse_date(entry_id, "date", entry_date)
        reason = _validate_reason(source, f"retired {entry_id} reason", item["reason"])
        replaced_by_raw = item["replaced_by"]
        if not isinstance(replaced_by_raw, list) or not all(
            isinstance(u, str) and UUID4_RE.fullmatch(u) for u in replaced_by_raw
        ):
            raise CatalogError(f"{source}: {entry_id} replaced_by must be a list of UUIDv4 strings")
        if replaced_by_raw != sorted(set(replaced_by_raw)):
            raise CatalogError(f"{source}: {entry_id} replaced_by must be distinct and sorted")
        if status == "deprecated" and replaced_by_raw:
            raise CatalogError(f"{source}: deprecated {entry_id} must have empty replaced_by")
        if status == "revoked" and not replaced_by_raw:
            raise CatalogError(f"{source}: revoked {entry_id} must list at least one replaced_by UUID")
        sort_key = (entry_id, entry_uuid)
        if prev_retired_key is not None and sort_key <= prev_retired_key:
            raise CatalogError(f"{source}: retired entries must be strictly sorted by (id, uuid)")
        prev_retired_key = sort_key
        if entry_uuid in retired_by_uuid:
            raise CatalogError(f"{source}: duplicate retired uuid: {entry_uuid}")
        if entry_id in seen_retired_ids:
            raise CatalogError(f"{source}: duplicate retired id: {entry_id}")
        seen_retired_ids.add(entry_id)
        retired_by_uuid[entry_uuid] = RetiredEntry(
            id=entry_id,
            uuid=entry_uuid,
            status=status,
            date=entry_date,
            reason=reason,
            replaced_by=tuple(replaced_by_raw),
        )

    renumbered_by_old_id: dict[str, RenumberedIdEntry] = {}
    prev_renum_key: tuple[str, str] | None = None
    for item in data["renumbered_ids"]:
        if not isinstance(item, dict) or tuple(item.keys()) != RENUMBERED_KEYS:
            raise CatalogError(f"{source}: invalid renumbered_ids entry keys")
        old_id = item["old_id"]
        entry_uuid = item["uuid"]
        entry_date = item["date"]
        if not isinstance(old_id, str) or not TECHNIQUE_ID.fullmatch(old_id):
            raise CatalogError(f"{source}: invalid renumbered old_id: {old_id!r}")
        if not isinstance(entry_uuid, str) or not UUID4_RE.fullmatch(entry_uuid):
            raise CatalogError(f"{source}: invalid renumbered UUIDv4: {entry_uuid!r}")
        if not isinstance(entry_date, str):
            raise CatalogError(f"{source}: renumbered date must be a string")
        _parse_date(old_id, "date", entry_date)
        reason = _validate_reason(source, f"renumbered {old_id} reason", item["reason"])
        sort_key = (old_id, entry_uuid)
        if prev_renum_key is not None and sort_key <= prev_renum_key:
            raise CatalogError(f"{source}: renumbered_ids entries must be strictly sorted by (old_id, uuid)")
        prev_renum_key = sort_key
        if old_id in renumbered_by_old_id:
            raise CatalogError(f"{source}: duplicate renumbered old_id: {old_id}")
        renumbered_by_old_id[old_id] = RenumberedIdEntry(
            old_id=old_id,
            uuid=entry_uuid,
            date=entry_date,
            reason=reason,
        )
    return Registry(
        retired_by_uuid=MappingProxyType(retired_by_uuid),
        renumbered_by_old_id=MappingProxyType(renumbered_by_old_id),
    )


def _validate_registry(
    active_by_id: Mapping[str, str],
    registry: Registry,
    source: str,
) -> None:
    active_ids = set(active_by_id.keys())
    active_uuids = set(active_by_id.values())
    retired_uuids = set(registry.retired_by_uuid.keys())
    retired_ids = {entry.id for entry in registry.retired_by_uuid.values()}
    renumbered_old_ids = set(registry.renumbered_by_old_id.keys())

    uuid_overlap = sorted(retired_uuids & active_uuids)
    if uuid_overlap:
        raise CatalogError(f"{source}: retired UUID(s) still active: {', '.join(uuid_overlap)}")
    for label, left, right in (
        ("active and retired", active_ids, retired_ids),
        ("active and renumbered", active_ids, renumbered_old_ids),
        ("retired and renumbered", retired_ids, renumbered_old_ids),
    ):
        overlap = sorted(left & right)
        if overlap:
            raise CatalogError(f"{source}: overlapping IDs between {label}: {', '.join(overlap)}")

    known_uuids = active_uuids | retired_uuids
    for entry in registry.renumbered_by_old_id.values():
        if entry.uuid not in known_uuids:
            raise CatalogError(f"{source}: renumbered {entry.old_id} references unknown uuid {entry.uuid}")
    for entry in registry.retired_by_uuid.values():
        for succ in entry.replaced_by:
            if succ not in known_uuids:
                raise CatalogError(f"{source}: retired {entry.id} replaced_by unknown uuid {succ}")

    # Iterative three-color DFS over the retired replacement graph (no recursion limit).
    color: dict[str, int] = {}
    for start in registry.retired_by_uuid:
        if color.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        color[start] = 1
        while stack:
            node, idx = stack[-1]
            succs = registry.retired_by_uuid[node].replaced_by
            if idx >= len(succs):
                color[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, idx + 1)
            nxt = succs[idx]
            if nxt not in registry.retired_by_uuid:
                continue
            state = color.get(nxt, 0)
            if state == 1:
                raise CatalogError(f"{source}: replacement cycle detected involving {nxt}")
            if state == 0:
                color[nxt] = 1
                stack.append((nxt, 0))


@functools.lru_cache(maxsize=1)
def _git_local_env_vars() -> tuple[str, ...]:
    boot_env = {k: v for k, v in os.environ.items() if k in ("PATH", "PATHEXT", "SYSTEMROOT", "SystemRoot", "WINDIR", "TMP", "TEMP")}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            env=boot_env,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CatalogError(f"git command unavailable: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CatalogError(f"git rev-parse --local-env-vars failed: {err}")
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogError(f"git rev-parse --local-env-vars produced non-UTF-8 output: {exc}") from exc
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def _git_env() -> dict[str, str]:
    strip_vars = set(_git_local_env_vars())
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in strip_vars:
            continue
        if key.startswith("GIT_CONFIG_"):
            continue
        env[key] = value
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _run_git(root: Path, args: Sequence[str], *, binary: bool = False) -> bytes | str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            env=_git_env(),
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CatalogError(f"git command unavailable: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CatalogError(f"git {' '.join(args)} failed: {err}")
    if binary:
        return proc.stdout
    try:
        return proc.stdout.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise CatalogError(f"git {' '.join(args)} produced non-UTF-8 output: {exc}") from exc


def _validate_git_ref(ref: str) -> None:
    if not ref or ref.startswith("-") or any(ch in ref for ch in ("\x00", "\r", "\n", ":")):
        raise CatalogError(f"invalid git ref: {ref!r}")


def _check_git_repo_isolated(root: Path) -> None:
    toplevel = _run_git(root, ("rev-parse", "--show-toplevel"))
    assert isinstance(toplevel, str)
    if Path(toplevel).resolve() != root.resolve():
        raise CatalogError(f"{root}: must be git repository toplevel (got {toplevel})")
    grafts_raw = _run_git(root, ("rev-parse", "--path-format=absolute", "--git-path", "info/grafts"))
    assert isinstance(grafts_raw, str)
    grafts_lines = grafts_raw.splitlines()
    if len(grafts_lines) != 1 or not Path(grafts_lines[0]).is_absolute():
        raise CatalogError(f"{root}: unexpected git grafts path output: {grafts_raw!r}")
    grafts_path = grafts_lines[0]
    try:
        os.lstat(grafts_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise CatalogError(f"{grafts_path}: cannot inspect info/grafts: {exc}") from exc
    else:
        raise CatalogError(f"{grafts_path}: info/grafts is not allowed")


def _resolve_commit_sha(root: Path, ref: str) -> str:
    _validate_git_ref(ref)
    sha = _run_git(root, ("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"))
    assert isinstance(sha, str)
    if not SHA_RE.fullmatch(sha):
        raise CatalogError(f"invalid commit SHA for {ref!r}: {sha!r}")
    return sha


def _ls_tree_entry(root: Path, sha: str, relpath: str) -> tuple[str, str] | None:
    out = _run_git(root, ("ls-tree", "-z", sha, "--", relpath), binary=True)
    assert isinstance(out, bytes)
    if not out:
        return None
    records = [part for part in out.split(b"\x00") if part]
    if len(records) != 1:
        raise CatalogError(f"{sha}:{relpath}: unexpected ls-tree output")
    try:
        meta, raw_path = records[0].split(b"\t", 1)
        if raw_path.decode("utf-8") != relpath:
            raise CatalogError(f"{sha}:{relpath}: unexpected ls-tree path")
        mode, obj_type, _oid = meta.decode("ascii").split(" ", 2)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogError(f"{sha}:{relpath}: malformed ls-tree output: {exc}") from exc
    return mode, obj_type


def _ls_tree_blob(root: Path, sha: str, relpath: str) -> bool:
    entry = _ls_tree_entry(root, sha, relpath)
    if entry is None:
        return False
    mode, obj_type = entry
    if obj_type != "blob" or mode not in ("100644", "100755"):
        raise CatalogError(f"{sha}:{relpath}: must be a regular git blob (got {mode} {obj_type})")
    return True


def load_base_snapshot(
    root: Path,
    ref: str,
    *,
    allow_missing_registry: bool = False,
) -> BaseSnapshot:
    """Load and validate technique records and registry from a Git commit."""
    _validate_git_ref(ref)
    _check_git_repo_isolated(root)
    sha = _resolve_commit_sha(root, ref)
    catalog_entry = _ls_tree_entry(root, sha, "catalog")
    if catalog_entry is not None and catalog_entry != ("040000", "tree"):
        raise CatalogError(f"{sha}:catalog: must be a directory tree")
    if not _ls_tree_blob(root, sha, "FT3_Techniques.json"):
        raise CatalogError(f"{sha}:FT3_Techniques.json: missing baseline techniques file")
    raw_tech = _run_git(root, ("show", f"{sha}:FT3_Techniques.json"), binary=True)
    assert isinstance(raw_tech, bytes)
    tech_data = _parse_json_strict(raw_tech, f"{sha}:FT3_Techniques.json", "techniques JSON", reject_bom=True)
    if not isinstance(tech_data, list):
        raise CatalogError(f"{sha}:FT3_Techniques.json: expected a JSON array")
    validated_rows = tuple(
        MappingProxyType(_validate_record_mapping(f"{sha}:FT3_Techniques.json[{idx}]", row, TECHNIQUE_JSON_FIELDS))
        for idx, row in enumerate(tech_data)
    )
    _validate_technique_rows(validated_rows, tactic_names=None)
    rows_by_uuid = {row["uuid"]: row for row in validated_rows}
    by_id = {row["id"]: row["uuid"] for row in validated_rows}

    if _ls_tree_blob(root, sha, "catalog/retired-uuids.json"):
        raw_reg = _run_git(root, ("show", f"{sha}:catalog/retired-uuids.json"), binary=True)
        assert isinstance(raw_reg, bytes)
        registry = _parse_retired_uuids(raw_reg, f"{sha}:catalog/retired-uuids.json")
    elif allow_missing_registry:
        registry = Registry(
            retired_by_uuid=MappingProxyType({}),
            renumbered_by_old_id=MappingProxyType({}),
        )
    else:
        raise CatalogError(f"{sha}:catalog/retired-uuids.json: missing baseline registry")

    _validate_registry(by_id, registry, f"{sha}:catalog/retired-uuids.json")
    return BaseSnapshot(
        commit=sha,
        rows_by_uuid=MappingProxyType(rows_by_uuid),
        by_id=MappingProxyType(by_id),
        registry=registry,
    )


def _load_historical_techniques(root: Path, sha: str) -> tuple[set[str], dict[str, str] | None]:
    source = f"{sha}:FT3_Techniques.json"
    if not _ls_tree_blob(root, sha, "FT3_Techniques.json"):
        raise CatalogError(f"{source}: missing historical techniques blob")
    raw = _run_git(root, ("show", f"{sha}:FT3_Techniques.json"), binary=True)
    assert isinstance(raw, bytes)
    rows = _parse_json_strict(raw, source, "historical techniques JSON", reject_bom=True)
    if not isinstance(rows, list):
        raise CatalogError(f"{source}: expected a JSON array")
    ids: list[str] = []
    has_uuid = False
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise CatalogError(f"{source}[{idx}]: expected object")
        row_id = row.get("id")
        if not isinstance(row_id, str) or not TECHNIQUE_ID.fullmatch(row_id):
            raise CatalogError(f"{source}[{idx}]: invalid technique id {row_id!r}")
        ids.append(row_id)
        if "uuid" in row:
            has_uuid = True
    if not has_uuid:
        return set(ids), None
    id_to_uuid: dict[str, str] = {}
    seen_uuids: set[str] = set()
    for idx, row in enumerate(rows):
        row_id = row["id"]
        row_uuid = row.get("uuid")
        if not isinstance(row_uuid, str) or not UUID4_RE.fullmatch(row_uuid):
            raise CatalogError(f"{source}[{idx}]: invalid or missing UUIDv4 on UUID-bearing commit")
        if row_id in id_to_uuid:
            raise CatalogError(f"{source}[{idx}]: duplicate technique id {row_id!r} on UUID-bearing commit")
        if row_uuid in seen_uuids:
            raise CatalogError(f"{source}[{idx}]: duplicate uuid {row_uuid!r} on UUID-bearing commit")
        id_to_uuid[row_id] = row_uuid
        seen_uuids.add(row_uuid)
    return set(id_to_uuid.keys()), id_to_uuid


def verify_history_continuity(
    root: Path,
    start_ref: str | None,
    end_ref: str,
) -> list[str]:
    """Audit historical technique ID and UUID continuity across every commit and parent."""
    _validate_git_ref(end_ref)
    if start_ref is not None:
        _validate_git_ref(start_ref)
    _check_git_repo_isolated(root)
    is_shallow = _run_git(root, ("rev-parse", "--is-shallow-repository"))
    if is_shallow == "true":
        raise CatalogError(f"{root}: shallow repository history is incomplete")
    end_sha = _resolve_commit_sha(root, end_ref)
    if start_ref is not None:
        start_sha = _resolve_commit_sha(root, start_ref)
        try:
            _run_git(root, ("merge-base", "--is-ancestor", start_sha, end_sha))
        except CatalogError as exc:
            raise CatalogError(
                f"{start_ref} ({start_sha}) is not an ancestor of {end_ref} ({end_sha})"
            ) from exc
        rev_range = f"{start_sha}..{end_sha}"
    else:
        rev_range = end_sha

    raw_log = _run_git(root, ("rev-list", "--parents", "--reverse", rev_range))
    assert isinstance(raw_log, str)
    cache: dict[str, tuple[set[str], dict[str, str] | None]] = {}

    def snapshot(commit_sha: str) -> tuple[set[str], dict[str, str] | None]:
        if commit_sha not in cache:
            cache[commit_sha] = _load_historical_techniques(root, commit_sha)
        return cache[commit_sha]

    violations: list[str] = []
    for line in raw_log.splitlines():
        parts = line.split()
        if not parts:
            continue
        commit_sha, parents = parts[0], parts[1:]
        child_ids, child_map = snapshot(commit_sha)
        child_uuids = set(child_map.values()) if child_map is not None else set()
        for parent_sha in parents:
            _run_git(root, ("cat-file", "-e", f"{parent_sha}^{{commit}}"))
            parent_ids, parent_map = snapshot(parent_sha)
            removed = sorted(parent_ids - child_ids)
            if removed:
                violations.append(
                    f"{commit_sha}: removed technique ID(s) relative to {parent_sha}: {', '.join(removed)}"
                )
            if parent_map is not None:
                if child_map is None:
                    violations.append(
                        f"{commit_sha}: dropped uuid field relative to {parent_sha}"
                    )
                else:
                    for tid, p_uuid in sorted(parent_map.items()):
                        if tid in child_map and child_map[tid] != p_uuid:
                            violations.append(
                                f"{commit_sha}: {tid} uuid changed relative to {parent_sha} "
                                f"({p_uuid} -> {child_map[tid]})"
                            )
                        if p_uuid not in child_uuids:
                            violations.append(
                                f"{commit_sha}: {tid} uuid {p_uuid} disappeared relative to {parent_sha}"
                            )
    return violations


def check_uuid_permanence(
    base_by_id: Mapping[str, str],
    current_by_id: Mapping[str, str],
    retired_by_uuid: Mapping[str, RetiredEntry],
    renumbered_by_old_id: Mapping[str, RenumberedIdEntry],
    base_retired_by_uuid: Mapping[str, RetiredEntry],
    base_renumbered_by_old_id: Mapping[str, RenumberedIdEntry],
) -> list[str]:
    """Enforce permanent, append-only technique UUID and display-ID history."""
    if not base_by_id:
        return ["empty baseline technique set"]
    if not current_by_id:
        return ["empty current technique set"]

    violations: list[str] = []
    current_uuids = set(current_by_id.values())
    base_uuids = set(base_by_id.values())
    base_retired_uuids = set(base_retired_by_uuid.keys())

    # Append-only checks on existing registry entries.
    for value_uuid, base_entry in sorted(base_retired_by_uuid.items()):
        curr_entry = retired_by_uuid.get(value_uuid)
        if curr_entry != base_entry:
            violations.append(f"{base_entry.id}: retired registry entry {value_uuid} was modified or removed")
    for old_id, base_entry in sorted(base_renumbered_by_old_id.items()):
        curr_entry = renumbered_by_old_id.get(old_id)
        if curr_entry != base_entry:
            violations.append(f"{old_id}: renumbered registry entry was modified or removed")

    # No fabricated/mistaken new retired entries, and fresh active successors for revocations.
    for value_uuid, entry in sorted(retired_by_uuid.items()):
        if value_uuid in base_retired_by_uuid:
            continue
        if base_by_id.get(entry.id) != value_uuid:
            violations.append(f"{entry.id}: fabricated or mismatched retired entry for uuid {value_uuid}")
        if entry.id in current_by_id or value_uuid in current_uuids:
            violations.append(f"{entry.id}: newly retired entry {value_uuid} is still active")
        if entry.status == "revoked":
            if not entry.replaced_by:
                violations.append(f"{entry.id}: revoked entry {value_uuid} missing replaced_by successors")
            for succ in entry.replaced_by:
                if succ not in current_uuids:
                    violations.append(f"{entry.id}: revoked successor {succ} is not active")
                if succ in base_uuids or succ in base_retired_uuids:
                    violations.append(f"{entry.id}: revoked successor {succ} is not a newly minted UUID")

    # No fabricated/mistaken new renumbered_ids entries.
    for old_id, entry in sorted(renumbered_by_old_id.items()):
        if old_id in base_renumbered_by_old_id:
            continue
        if base_by_id.get(old_id) != entry.uuid:
            violations.append(f"{old_id}: fabricated or mismatched renumbered entry for uuid {entry.uuid}")
        if old_id in current_by_id:
            violations.append(f"{old_id}: newly renumbered old_id is still active")
        if entry.uuid not in current_uuids:
            violations.append(f"{old_id}: newly renumbered uuid {entry.uuid} is not active")

    # Overlapping active IDs must retain the exact same UUID.
    for tid in sorted(set(base_by_id) & set(current_by_id)):
        if base_by_id[tid] != current_by_id[tid]:
            violations.append(f"{tid}: uuid changed ({base_by_id[tid]} -> {current_by_id[tid]})")

    # Disappearing active IDs must be recorded in retired or renumbered_ids.
    for tid, value_uuid in sorted(base_by_id.items()):
        if tid in current_by_id:
            continue
        if value_uuid in current_uuids:
            renum = renumbered_by_old_id.get(tid)
            if renum is None or renum.uuid != value_uuid:
                violations.append(f"{tid}: renumbered uuid {value_uuid} missing from renumbered_ids")
        else:
            ret = retired_by_uuid.get(value_uuid)
            if ret is None or ret.id != tid:
                violations.append(
                    f"{tid}: uuid {value_uuid} removed without matching retired-uuids.json entry"
                )
    return violations


def load_catalog(root: Path) -> Catalog:
    """Return ordered V1 records after strict structural, reference, and registry checks."""
    _require_catalog_dir(root / "catalog")
    order = _order(root)
    tactics = _records(root, "tactics", order["tactics"], TACTIC_FIELDS)
    techniques = _records(root, "techniques", order["techniques"], TECHNIQUE_JSON_FIELDS)
    findings = _reference_findings(tactics, techniques)
    expected = _expected_findings(root)
    if findings != expected:
        added = [dict(finding) for finding in findings if finding not in expected]
        removed = [dict(finding) for finding in expected if finding not in findings]
        raise CatalogError(
            f"reference findings differ from accepted policy: new={added}, stale={removed}"
        )
    registry_path = root / "catalog/retired-uuids.json"
    registry = _parse_retired_uuids(_read_catalog_bytes(registry_path), str(registry_path))
    active_by_id = {row["id"]: row["uuid"] for row in techniques}
    _validate_registry(active_by_id, registry, str(registry_path))
    return Catalog(
        tactics=tactics,
        techniques=techniques,
        reference_findings=findings,
        registry=registry,
    )
