"""Load and validate the authored FT3 V1 YAML catalog."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Mapping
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
REFERENCE_KEYS: tuple[str, ...] = ("rule", "id", "field", "value")
FORMULA_PREFIXES: tuple[str, ...] = (
    "=", "+", "-", "@", "\t", "\n", "\r", "\uff1d", "\uff0b", "\uff0d", "\uff20",
)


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
class Catalog:
    tactics: tuple[Mapping[str, str], ...]
    techniques: tuple[Mapping[str, str], ...]
    reference_findings: tuple[Mapping[str, str], ...]


def read_regular_file(path: Path) -> tuple[bytes, int]:
    """Read a regular non-symlink file safely, returning (bytes, mode)."""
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
            return stream.read(), stat.S_IMODE(st.st_mode)
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "symlink not allowed", str(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    with path.open("rb") as stream:
        st2 = os.fstat(stream.fileno())
        if not stat.S_ISREG(st2.st_mode) or (st.st_dev, st.st_ino) != (st2.st_dev, st2.st_ino):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return stream.read(), stat.S_IMODE(st2.st_mode)


def _read_catalog_bytes(path: Path) -> bytes:
    try:
        return read_regular_file(path)[0]
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise CatalogError(f"{path}: catalog symlink is not allowed") from exc
        if exc.errno in (errno.EISDIR, errno.EINVAL):
            raise CatalogError(f"{path}: catalog path must be a regular file") from exc
        raise CatalogError(f"{path}: cannot read file: {exc}") from exc


def _load_yaml(path: Path) -> Any:
    raw = _read_catalog_bytes(path)
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CatalogError(f"{path}: UTF-8 BOM is not allowed in YAML")
    if b"\r" in raw:
        raise CatalogError(f"{path}: CR/CRLF line endings are not allowed in YAML")
    try:
        return yaml.load(raw.decode("utf-8"), Loader=StrictLoader)
    except CatalogError as exc:
        raise CatalogError(f"{path}: {exc}") from exc
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
        raise CatalogError(f"{path}: cannot read YAML: {exc}") from exc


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
        record = _load_yaml(path)
        if not isinstance(record, dict):
            raise CatalogError(f"{path}: record must be a mapping")
        missing = set(fields) - set(record)
        unknown = set(record) - set(fields)
        if unknown:
            raise CatalogError(f"{path}: unknown fields: {', '.join(sorted(unknown))}")
        if missing:
            raise CatalogError(f"{path}: missing fields: {', '.join(sorted(missing))}")
        for field in fields:
            value = record[field]
            if not isinstance(value, str):
                raise CatalogError(f"{path}: {field} must be a string")
            if "\r" in value or "\x00" in value:
                raise CatalogError(f"{path}: {field} contains disallowed control characters")
            if value.startswith(FORMULA_PREFIXES):
                raise CatalogError(f"{path}: {field} must not start with a spreadsheet formula prefix")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise CatalogError(f"{path}: {field} must be valid UTF-8") from exc
        if record[key] != record_id:
            raise CatalogError(f"{path}: {key} must match filename")
        result.append(MappingProxyType({field: record[field] for field in fields}))
    return tuple(result)


def _parse_date(record_id: str, field: str, value: str) -> date:
    if not DATE_RE.fullmatch(value):
        raise CatalogError(f"{record_id}: {field} must use MM/DD/YYYY format: {value!r}")
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError as exc:
        raise CatalogError(f"{record_id}: invalid {field} date: {value}") from exc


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
    top_level_ids = {row["id"] for row in techniques if "." not in row["id"]}
    seen_uuids: set[str] = set()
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
        if row["tactics"] not in tactic_names:
            findings.append(_finding("unknown-tactic", record_id, "tactics", row["tactics"]))
        parent = row["sub-technique of"]
        if not is_child:
            if parent:
                findings.append(_finding("unexpected-parent", record_id, "sub-technique of", parent))
        elif not parent:
            findings.append(_finding("missing-parent", record_id, "sub-technique of", ""))
        elif parent not in top_level_ids:
            findings.append(_finding("unknown-parent", record_id, "sub-technique of", parent))
        elif parent != record_id.split(".")[0]:
            findings.append(_finding("parent-prefix-mismatch", record_id, "sub-technique of", parent))
    return tuple(sorted(findings, key=_finding_key))


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CatalogError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _expected_findings(root: Path) -> tuple[Mapping[str, str], ...]:
    path = root / "catalog/reference-exceptions.json"
    raw = _read_catalog_bytes(path)
    if b"\r" in raw:
        raise CatalogError(f"{path}: CR/CRLF line endings are not allowed in reference exceptions")
    try:
        policy = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
    except (ValueError, RecursionError) as exc:
        raise CatalogError(f"{path}: cannot read reference exceptions: {exc}") from exc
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


def check_uuid_permanence(
    base_by_id: Mapping[str, str],
    current_by_id: Mapping[str, str],
) -> list[str]:
    """Check that existing technique UUIDs are neither replaced nor silently removed."""
    if not base_by_id:
        return ["empty baseline technique set"]
    current_uuids = set(current_by_id.values())
    violations: list[str] = []
    for tid in sorted(set(base_by_id) & set(current_by_id)):
        if base_by_id[tid] != current_by_id[tid]:
            violations.append(f"{tid}: uuid changed ({base_by_id[tid]} -> {current_by_id[tid]})")
    for tid, value_uuid in sorted(base_by_id.items()):
        if tid not in current_by_id and value_uuid not in current_uuids:
            violations.append(
                f"{tid}: uuid {value_uuid} removed (confirm intentional retirement or merge in review)"
            )
    return violations


def load_catalog(root: Path) -> Catalog:
    """Return ordered V1 records after strict structural and reference checks."""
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
    return Catalog(tactics=tactics, techniques=techniques, reference_findings=findings)
