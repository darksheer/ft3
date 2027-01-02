"""Deterministic STIX 2.1 bundle export for FT3 V1."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import Catalog, CatalogError, canonical_json_bytes, load_catalog
from .release import _resolve_safe_out_dir, _write_release_outputs_safely, parse_semver
from .author import write_stdout_text


# Fixed FT3 V1 UUIDv5 namespace (distinct from the STIX SCO namespace).
FT3_STIX_NAMESPACE = uuid.UUID("b8c8d2b5-1a8f-49b5-b4a6-52fd60246977")
FT3_STATIC_CREATED = "2024-01-30T00:00:00.000Z"
FT3_SOURCE_NAME = "ft3"
FT3_DOMAIN = "ft3"
FT3_KILL_CHAIN = "ft3"
FT3_PLATFORMS: tuple[str, ...] = ("Digital Commerce",)
FT3_MARKING_STATEMENT = "MIT License. Copyright (c) 2025 Stripe, Inc. See LICENSE.md."
STIX_SPEC_VERSION = "2.1"
STIX_FILENAME = "FT3_STIX.json"


def _mmddyyyy_to_stix_ts(value: str) -> str:
    """Convert strict MM/DD/YYYY calendar date into STIX 2.1 millisecond UTC timestamp."""
    parsed = datetime.strptime(value, "%m/%d/%Y")
    return parsed.strftime("%Y-%m-%dT00:00:00.000Z")


def _tactic_shortname(name: str) -> str:
    """Derive a lowercase kebab-case shortname from a tactic display name."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise CatalogError(f"cannot derive STIX tactic shortname from {name!r}")
    return slug


def _build_tactic_shortnames(catalog: Catalog) -> dict[str, str]:
    """Map tactic display name -> collision-free STIX shortname."""
    by_name: dict[str, str] = {}
    used_slugs: dict[str, str] = {}
    for tactic in catalog.tactics:
        tname = tactic["name"]
        slug = _tactic_shortname(tname)
        if slug in used_slugs:
            raise CatalogError(
                f"STIX tactic shortname collision: {tname!r} and {used_slugs[slug]!r} both map to {slug!r}"
            )
        by_name[tname] = slug
        used_slugs[slug] = tname
    return by_name


def _uuid5_id(prefix: str, key: str) -> str:
    return f"{prefix}--{uuid.uuid5(FT3_STIX_NAMESPACE, key)}"


def render_stix_bundle(catalog: Catalog, *, tag: str) -> bytes:
    """Render a deterministic, spec-valid STIX 2.1 bundle for FT3 V1.

    - Uses each technique's authored permanent UUIDv4 ``stix_id`` verbatim.
    - Omits ``spec_version`` on the root ``bundle`` (STIX 2.1 §8.1) and omits
      ``modified``/``revoked`` on immutable ``marking-definition`` (§7.2.1).
    - Derives every timestamp deterministically from catalog record dates
      formatted to millisecond UTC precision (``.000Z``).
    - Fails closed if ``catalog/retired-uuids.json`` contains retired entries,
      because historical ``name`` and original ``created`` metadata are not
      stored in the registry.
    """
    parse_semver(tag)
    if catalog.registry.retired_by_uuid:
        raise CatalogError(
            "cannot export STIX 2.1 stubs for retired entries in retired-uuids.json: "
            "historical name and created timestamps require prior-release lookup"
        )

    tactic_shortnames = _build_tactic_shortnames(catalog)

    all_modified: list[str] = [
        _mmddyyyy_to_stix_ts(row["last_modified"])
        for row in (*catalog.tactics, *catalog.techniques)
    ]
    catalog_modified = max(all_modified) if all_modified else FT3_STATIC_CREATED

    identity_id = _uuid5_id("identity", "identity:ft3-framework")
    marking_id = _uuid5_id("marking-definition", "marking:mit-stripe-ft3")
    matrix_id = _uuid5_id("x-mitre-matrix", "matrix:ft3-v1")

    identity: dict[str, Any] = {
        "type": "identity",
        "spec_version": STIX_SPEC_VERSION,
        "id": identity_id,
        "created": FT3_STATIC_CREATED,
        "modified": FT3_STATIC_CREATED,
        "name": "FT3 Framework",
        "description": "Fraud Tools, Tactics, and Techniques (FT3) framework for digital commerce and payments.",
        "identity_class": "organization",
    }

    marking: dict[str, Any] = {
        "type": "marking-definition",
        "spec_version": STIX_SPEC_VERSION,
        "id": marking_id,
        "created_by_ref": identity_id,
        "created": FT3_STATIC_CREATED,
        "definition_type": "statement",
        "definition": {"statement": FT3_MARKING_STATEMENT},
    }

    tactic_objects: list[dict[str, Any]] = []
    tactic_refs: list[str] = []
    for tactic in catalog.tactics:
        tid = tactic["ID"]
        t_stix_id = _uuid5_id("x-mitre-tactic", f"tactic:{tid}")
        tactic_refs.append(t_stix_id)
        ext_ref: dict[str, str] = {
            "source_name": FT3_SOURCE_NAME,
            "external_id": tid,
        }
        if tactic["url"]:
            ext_ref["url"] = tactic["url"]
        tactic_objects.append(
            {
                "type": "x-mitre-tactic",
                "spec_version": STIX_SPEC_VERSION,
                "id": t_stix_id,
                "created_by_ref": identity_id,
                "created": _mmddyyyy_to_stix_ts(tactic["created"]),
                "modified": _mmddyyyy_to_stix_ts(tactic["last_modified"]),
                "object_marking_refs": [marking_id],
                "name": tactic["name"],
                "description": tactic["description"],
                "external_references": [ext_ref],
                "x_mitre_domains": [FT3_DOMAIN],
                "x_mitre_shortname": tactic_shortnames[tactic["name"]],
                "x_mitre_version": "1.0",
            }
        )

    matrix: dict[str, Any] = {
        "type": "x-mitre-matrix",
        "spec_version": STIX_SPEC_VERSION,
        "id": matrix_id,
        "created_by_ref": identity_id,
        "created": FT3_STATIC_CREATED,
        "modified": catalog_modified,
        "object_marking_refs": [marking_id],
        "name": "FT3 V1 Matrix",
        "description": "Fraud Tools, Tactics, and Techniques (FT3) 1.0 digital-commerce fraud matrix.",
        "external_references": [{"source_name": FT3_SOURCE_NAME, "external_id": "ft3-v1"}],
        "tactic_refs": tactic_refs,
        "x_mitre_domains": [FT3_DOMAIN],
        "x_mitre_version": "1.0",
    }

    tech_by_id = {row["id"]: row for row in catalog.techniques}
    attack_patterns: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []

    for row in catalog.techniques:
        is_sub = row["is_sub-technique"] == "TRUE"
        created_ts = _mmddyyyy_to_stix_ts(row["created"])
        modified_ts = _mmddyyyy_to_stix_ts(row["last_modified"])
        ext_ref = {
            "source_name": FT3_SOURCE_NAME,
            "external_id": row["id"],
        }
        if row["url"]:
            ext_ref["url"] = row["url"]

        ap: dict[str, Any] = {
            "type": "attack-pattern",
            "spec_version": STIX_SPEC_VERSION,
            "id": row["stix_id"],
            "created_by_ref": identity_id,
            "created": created_ts,
            "modified": modified_ts,
            "object_marking_refs": [marking_id],
            "name": row["name"],
            "description": row["description"],
            "external_references": [ext_ref],
            "x_mitre_domains": [FT3_DOMAIN],
            "x_mitre_is_subtechnique": is_sub,
            "x_mitre_platforms": list(FT3_PLATFORMS),
            "x_mitre_version": "1.0",
        }
        if row["detection"]:
            ap["x_mitre_detection"] = row["detection"]

        tactic_name = row["tactics"]
        if tactic_name in tactic_shortnames:
            ap["kill_chain_phases"] = [
                {
                    "kill_chain_name": FT3_KILL_CHAIN,
                    "phase_name": tactic_shortnames[tactic_name],
                }
            ]
        else:
            ap["x_ft3_unresolved_tactic"] = tactic_name

        attack_patterns.append(ap)

        if is_sub:
            parent_id = row["sub-technique of"]
            parent = tech_by_id.get(parent_id)
            if parent is None:
                raise CatalogError(
                    f"STIX export cannot resolve parent {parent_id!r} for sub-technique {row['id']}"
                )
            rel_created = max(created_ts, _mmddyyyy_to_stix_ts(parent["created"]))
            rel_modified = max(modified_ts, _mmddyyyy_to_stix_ts(parent["last_modified"]))
            rel_id = _uuid5_id("relationship", f"subtechnique-of:{row['uuid']}:{parent['uuid']}")
            relationships.append(
                {
                    "type": "relationship",
                    "spec_version": STIX_SPEC_VERSION,
                    "id": rel_id,
                    "created_by_ref": identity_id,
                    "created": rel_created,
                    "modified": rel_modified,
                    "object_marking_refs": [marking_id],
                    "relationship_type": "subtechnique-of",
                    "source_ref": row["stix_id"],
                    "target_ref": parent["stix_id"],
                }
            )

    objects: list[dict[str, Any]] = [
        identity,
        marking,
        *tactic_objects,
        matrix,
        *attack_patterns,
        *relationships,
    ]
    objects_digest = hashlib.sha256(canonical_json_bytes(objects)).hexdigest()
    bundle_id = _uuid5_id("bundle", f"bundle:{tag}:{objects_digest}")

    # Root STIX 2.1 bundle MUST NOT include spec_version (§8.1).
    bundle: dict[str, Any] = {
        "type": "bundle",
        "id": bundle_id,
        "objects": objects,
    }
    return canonical_json_bytes(bundle)


def export_stix_bundle(root: Path, *, tag: str, out_dir: str | Path) -> int:
    """Validate catalog and tag, then write FT3_STIX.json safely outside root."""
    parse_semver(tag)
    candidate = _resolve_safe_out_dir(root, out_dir)
    catalog = load_catalog(root)
    stix_bytes = render_stix_bundle(catalog, tag=tag)
    _write_release_outputs_safely(candidate, {STIX_FILENAME: stix_bytes})
    return 0 if write_stdout_text(f"generated {STIX_FILENAME} in {candidate}\n") else 1


__all__ = [
    "FT3_DOMAIN",
    "FT3_KILL_CHAIN",
    "FT3_PLATFORMS",
    "FT3_SOURCE_NAME",
    "FT3_STATIC_CREATED",
    "FT3_STIX_NAMESPACE",
    "STIX_FILENAME",
    "export_stix_bundle",
    "render_stix_bundle",
]
