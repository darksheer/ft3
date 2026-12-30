import json
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import yaml

from ft3_tools.catalog import (
    CatalogError,
    TACTIC_FIELDS,
    TECHNIQUE_JSON_FIELDS,
    check_uuid_permanence,
    load_catalog,
)
from tests.helpers import ROOT, create_symlink_or_skip, os_without_nofollow


SAMPLE_UUID_1 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SAMPLE_UUID_2 = "22222222-2222-4222-8222-222222222222"


def make_tactic(**overrides) -> dict[str, str]:
    return {
        "ID": "FTA001", "stix_id": "", "name": "Reconnaissance",
        "description": "A tactic", "url": "", "created": "01/30/2024",
        "last_modified": "01/30/2024", "domain": "ft3", "version": "V.1",
        **overrides,
    }


def make_technique(**overrides) -> dict[str, str]:
    value_uuid = overrides.get("uuid", SAMPLE_UUID_1)
    return {
        "id": "FT001", "stix_id": f"attack-pattern--{value_uuid}", "uuid": value_uuid,
        "name": "Example", "description": "A technique", "url": "",
        "created": "01/30/2024", "last_modified": "01/30/2024",
        "domain": "ft3", "version": "V.1", "tactics": "Reconnaissance",
        "detection": "", "data sources": "", "is_sub-technique": "FALSE",
        "sub-technique of": "", "defenses_bypassed": "", "contributors": "",
        "permissions_required": "", "supports_remote": "", "system_requirements": "",
        "impact_type": "", "effective_permissions": "", "relationship_citations": "",
        **overrides,
    }


def write_yaml(path: Path, data) -> None:
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
        newline="\n",
    )


def write_fixture(root: Path, *, tactics=None, techniques=None, order=None, exceptions=None) -> None:
    tactic_list = tactics if tactics is not None else [make_tactic()]
    technique_list = techniques if techniques is not None else [make_technique()]
    (root / "catalog/tactics").mkdir(parents=True, exist_ok=True)
    (root / "catalog/techniques").mkdir(parents=True, exist_ok=True)
    for tactic in tactic_list:
        write_yaml(root / f"catalog/tactics/{tactic['ID']}.yaml", tactic)
    for technique in technique_list:
        write_yaml(root / f"catalog/techniques/{technique['id']}.yaml", technique)
    write_yaml(
        root / "catalog/order.yaml",
        order or {"tactics": [t["ID"] for t in tactic_list], "techniques": [t["id"] for t in technique_list]},
    )
    (root / "catalog/reference-exceptions.json").write_text(
        json.dumps({"schema_version": 1, "findings": exceptions or []}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


class CatalogTests(unittest.TestCase):
    def test_loads_exact_fields_and_is_immutable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[make_technique(description="line1\nline2")])
            catalog = load_catalog(root)
            self.assertEqual(tuple(catalog.tactics[0]), TACTIC_FIELDS)
            self.assertEqual(tuple(catalog.techniques[0]), TECHNIQUE_JSON_FIELDS)
            self.assertEqual(catalog.techniques[0]["description"], "line1\nline2")
            self.assertIsInstance(catalog.tactics[0], MappingProxyType)
            self.assertIsInstance(catalog.techniques[0], MappingProxyType)
            with self.assertRaises(TypeError):
                catalog.tactics[0]["name"] = "mutated"  # type: ignore[index]

    def test_yaml_loader_rejects_unsafe_and_malformed_constructs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            path = root / "catalog/techniques/FT001.yaml"
            text = path.read_text(encoding="utf-8")
            for payload, expected in (
                (text.replace("'FALSE'", "FALSE"), "must be a string"),
                (text + "id: FT002\n", "duplicate key"),
                (text.replace("id: FT001", "id: &shared FT001"), "anchors and aliases"),
                (text + "unexpected: value\n", "unknown fields"),
                (text.replace("id: FT001", "id: !!str FT001"), "tags"),
                (text + "<<: {}\n", "merge keys"),
                (text + "1: value\n", "keys must be strings"),
                (text + "---\nvalue\n", "cannot read YAML"),
                (text.replace("created: 01/30/2024", "created: 2020-02-31"), "cannot read YAML"),
                (text.replace("name: Example", 'name: "\\UFFFFFFFF"'), "cannot read YAML"),
                (text.replace("name: Example", 'name: "=1+2"'), "formula prefix"),
                (text.replace("name: Example", 'name: "\\nabc"'), "formula prefix"),
                (text.replace("name: Example", 'name: "\\uff1d1+2"'), "formula prefix"),
                (text.replace("name: Example", 'name: "\\uff0b1"'), "formula prefix"),
                (text.replace("name: Example", 'name: "\\uff0d1"'), "formula prefix"),
                (text.replace("name: Example", 'name: "\\uff20SUM"'), "formula prefix"),
                (text.replace("name: Example", 'name: "a\\rb"'), "control characters"),
                (text.replace("name: Example", 'name: "a\\x00b"'), "control characters"),
                (text.replace("name: Example", 'name: "\\ud800"'), "valid UTF-8"),
                ("[]\n", "record must be a mapping"),
                (text.replace("url: ''\n", ""), "missing fields"),
                (text.replace("id: FT001", "id: FT002"), "match filename"),
            ):
                with self.subTest(expected=expected):
                    path.write_text(payload, encoding="utf-8", newline="\n")
                    with self.assertRaisesRegex(CatalogError, expected):
                        load_catalog(root)
            raw = text.encode("utf-8")
            for bpayload, expected in (
                (b"\xef\xbb\xbf" + raw, "BOM"),
                (raw.replace(b"\n", b"\r\n"), "CR/CRLF"),
            ):
                with self.subTest(expected=expected):
                    path.write_bytes(bpayload)
                    with self.assertRaisesRegex(CatalogError, expected):
                        load_catalog(root)
            path.write_bytes(raw)
            with patch("ft3_tools.catalog.yaml.load", side_effect=RecursionError("depth")):
                with self.assertRaisesRegex(CatalogError, "cannot read YAML"):
                    load_catalog(root)

    def test_order_manifest_validation(self):
        for label, payload, expected in (
            ("not mapping", "[]\n", "order manifest must contain"),
            ("extra key", "tactics: [FTA001]\ntechniques: [FT001]\nextra: []\n", "order manifest must contain"),
            ("bad id grammar", "tactics: [FTA001]\ntechniques: [BADID]\n", "invalid or duplicate"),
            ("duplicate id", "tactics: [FTA001]\ntechniques: [FT001, FT001]\n", "invalid or duplicate"),
            ("mismatch files", "tactics: [FTA001]\ntechniques: []\n", "does not match"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                (root / "catalog/order.yaml").write_text(payload, encoding="utf-8", newline="\n")
                with self.assertRaisesRegex(CatalogError, expected):
                    load_catalog(root)

    def test_directory_and_entry_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            (root / "catalog/techniques/.DS_Store").write_bytes(b"finder")
            load_catalog(root)
            (root / "catalog/techniques/extra.yml").write_bytes(b"x: y\n")
            with self.assertRaisesRegex(CatalogError, "non-YAML"):
                load_catalog(root)
            (root / "catalog/techniques/extra.yml").unlink()
            (root / "catalog/techniques/subdir").mkdir()
            with self.assertRaisesRegex(CatalogError, "non-regular"):
                load_catalog(root)
            (root / "catalog/techniques/subdir").rmdir()
            shutil.rmtree(root / "catalog/techniques")
            with self.assertRaisesRegex(CatalogError, "cannot inspect catalog directory"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaisesRegex(CatalogError, "cannot inspect catalog directory"):
                load_catalog(root)
            (root / "catalog").write_bytes(b"not a dir")
            with self.assertRaisesRegex(CatalogError, "must be a directory"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            fake_stat = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_reparse_tag=0xA0000003)
            with (
                patch("ft3_tools.catalog.stat.IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003, create=True),
                patch.object(Path, "lstat", return_value=fake_stat),
            ):
                with self.assertRaisesRegex(CatalogError, "symlink"):
                    load_catalog(root)

    def test_symlink_and_non_regular_catalog_files(self):
        for rel in ("catalog/techniques/FT001.yaml", "catalog/techniques/.DS_Store"):
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "public"
                write_fixture(root)
                outside = Path(temp) / "private.yaml"
                outside.write_bytes(b"x: y\n")
                target = root / rel
                target.unlink(missing_ok=True)
                create_symlink_or_skip(self, target, outside)
                with self.assertRaisesRegex(CatalogError, "symlink"):
                    load_catalog(root)
        for rel in ("catalog/order.yaml", "catalog/reference-exceptions.json"):
            with self.subTest(dir_rel=rel), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root)
                (root / rel).unlink()
                (root / rel).mkdir()
                with self.assertRaisesRegex(CatalogError, "regular file"):
                    load_catalog(root)
            with self.subTest(link_rel=rel), tempfile.TemporaryDirectory() as temp:
                root = Path(temp) / "public"
                write_fixture(root)
                outside = Path(temp) / "ext"
                outside.write_bytes((root / rel).read_bytes())
                (root / rel).unlink()
                create_symlink_or_skip(self, root / rel, outside)
                with self.assertRaisesRegex(CatalogError, "symlink"):
                    load_catalog(root)

    def test_non_nofollow_fallback_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            with patch("ft3_tools.catalog.os", os_without_nofollow()):
                self.assertEqual(len(load_catalog(root).techniques), 1)
                (root / "catalog/order.yaml").unlink()
                (root / "catalog/order.yaml").mkdir()
                with self.assertRaisesRegex(CatalogError, "regular file"):
                    load_catalog(root)

    def test_exact_reference_exception_and_stale_removal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            exc = {"rule": "unknown-tactic", "id": "FT001", "field": "tactics", "value": "Missing"}
            write_fixture(root, techniques=[make_technique(tactics="Missing")], exceptions=[exc])
            self.assertEqual(load_catalog(root).reference_findings, (MappingProxyType(exc),))
            write_fixture(root, techniques=[make_technique(tactics="Reconnaissance")], exceptions=[exc])
            with self.assertRaisesRegex(CatalogError, "stale="):
                load_catalog(root)

    def test_reference_exceptions_json_strict_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            policy_path = root / "catalog/reference-exceptions.json"
            for payload, pattern in (
                ('{"schema_version": true, "findings": []}', "invalid reference exception policy"),
                ('{"schema_version": 1.0, "findings": []}', "invalid reference exception policy"),
                ('{"schema_version": 2, "schema_version": 1, "findings": []}', "duplicate JSON key"),
                ('{"schema_version": 1, "findings": {}}', "invalid reference findings"),
                ('{"schema_version": 1, "findings": [{"rule": "x"}]}', "invalid reference findings"),
                ('{"schema_version": 1, "findings": [{"rule": "x", "id": "y", "field": "z", "value": 1}]}', "invalid reference findings"),
                ('{"schema_version": 1, "findings": [{"rule": "a", "id": "b", "field": "c", "value": "d"}, {"rule": "a", "id": "b", "field": "c", "value": "d"}]}', "duplicate reference findings"),
            ):
                with self.subTest(payload=payload):
                    policy_path.write_text(payload, encoding="utf-8", newline="\n")
                    with self.assertRaisesRegex(CatalogError, pattern):
                        load_catalog(root)
            for bpayload, pattern in (
                (b'\xef\xbb\xbf{"schema_version": 1, "findings": []}', "cannot read reference exceptions"),
                (b'{"schema_version": 1,\r\n "findings": []}\r\n', "CR/CRLF"),
            ):
                with self.subTest(bpayload=bpayload):
                    policy_path.write_bytes(bpayload)
                    with self.assertRaisesRegex(CatalogError, pattern):
                        load_catalog(root)
            policy_path.write_text('{"schema_version": 1, "findings": []}', encoding="utf-8", newline="\n")
            with patch("ft3_tools.catalog.json.loads", side_effect=RecursionError("depth")):
                with self.assertRaisesRegex(CatalogError, "cannot read reference exceptions"):
                    load_catalog(root)

    def test_semantic_validation_techniques_and_tactics(self):
        common_cases = [
            ("unpadded created", {"created": "1/30/2024"}, "MM/DD/YYYY"),
            ("impossible leap", {"created": "02/29/2025", "last_modified": "03/01/2025"}, "invalid created date"),
            ("impossible day", {"last_modified": "02/30/2024"}, "invalid last_modified date"),
            ("reversed chronology", {"created": "05/01/2024", "last_modified": "04/01/2024"}, "must not be after"),
            ("wrong version", {"version": "V.2"}, "version must be V.1"),
            ("empty name", {"name": ""}, "non-empty and trimmed"),
            ("untrimmed name", {"name": "Example "}, "non-empty and trimmed"),
            ("blank description", {"description": "   \n"}, "description must be non-empty"),
            ("domain not ft3", {"domain": "fraud-attack"}, "domain must be ft3"),
        ]
        for label, overrides, expected in common_cases:
            with self.subTest(target="technique", case=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root, techniques=[make_technique(**overrides)])
                with self.assertRaisesRegex(CatalogError, expected):
                    load_catalog(root)
            with self.subTest(target="tactic", case=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root, tactics=[make_tactic(**overrides)])
                with self.assertRaisesRegex(CatalogError, expected):
                    load_catalog(root)
        tech_only = [
            ("uppercase uuid", {"uuid": SAMPLE_UUID_1.upper(), "stix_id": f"attack-pattern--{SAMPLE_UUID_1.upper()}"}, "canonical lowercase UUIDv4"),
            ("uuidv5 rejected", {"uuid": "11111111-1111-5111-8111-111111111111", "stix_id": "attack-pattern--11111111-1111-5111-8111-111111111111"}, "canonical lowercase UUIDv4"),
            ("stix_id mismatch", {"stix_id": f"attack-pattern--{SAMPLE_UUID_2}"}, "stix_id must be"),
            ("bad is_sub-technique", {"is_sub-technique": "TRUE"}, "is_sub-technique must be FALSE"),
        ]
        for label, overrides, expected in tech_only:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                write_fixture(root, techniques=[make_technique(**overrides)])
                with self.assertRaisesRegex(CatalogError, expected):
                    load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, tactics=[make_tactic(stix_id="x-ft3--abc")])
            with self.assertRaisesRegex(CatalogError, "tactic stix_id must be empty"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, tactics=[make_tactic(ID="FTA001"), make_tactic(ID="FTA002")])
            with self.assertRaisesRegex(CatalogError, "tactic names must be unique"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[make_technique(id="FT001", uuid=SAMPLE_UUID_1), make_technique(id="FT002", uuid=SAMPLE_UUID_1)])
            with self.assertRaisesRegex(CatalogError, "duplicate uuid"):
                load_catalog(root)

    def test_parent_reference_and_subtechnique_flag_rules(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[make_technique(id="FT001", **{"sub-technique of": "FT999"})])
            with self.assertRaises(CatalogError) as ctx:
                load_catalog(root)
            self.assertIn("unexpected-parent", str(ctx.exception))
            self.assertNotIn("unknown-parent", str(ctx.exception))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "FALSE", "sub-technique of": "FT001"}),
                ],
            )
            with self.assertRaisesRegex(CatalogError, "is_sub-technique must be TRUE"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "TRUE", "sub-technique of": ""}),
                ],
            )
            with self.assertRaisesRegex(CatalogError, "missing-parent"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "TRUE", "sub-technique of": "FT001"}),
                    make_technique(id="FT001.002", uuid="33333333-3333-4333-8333-333333333333", **{"is_sub-technique": "TRUE", "sub-technique of": "FT001.001"}),
                ],
            )
            with self.assertRaisesRegex(CatalogError, "unknown-parent"):
                load_catalog(root)

    def test_check_uuid_permanence(self):
        base = {"FT001": SAMPLE_UUID_1, "FT002": SAMPLE_UUID_2}
        self.assertEqual(check_uuid_permanence({}, base), ["empty baseline technique set"])
        self.assertEqual(check_uuid_permanence(base, base), [])
        # Valid ID renumbering preserving the same UUID passes
        self.assertEqual(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1, "FT056": SAMPLE_UUID_2}), [])
        # Same-ID replacement, swap, and removal fail
        self.assertTrue(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_2, "FT002": SAMPLE_UUID_1}))
        self.assertTrue(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}))

    def test_new_wrong_existing_parent_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                techniques=[
                    make_technique(id="FT001", uuid=SAMPLE_UUID_1),
                    make_technique(id="FT002", uuid=SAMPLE_UUID_2),
                    make_technique(
                        id="FT001.001",
                        uuid="33333333-3333-4333-8333-333333333333",
                        **{"is_sub-technique": "TRUE", "sub-technique of": "FT002"},
                    ),
                ],
            )
            with self.assertRaisesRegex(CatalogError, "parent-prefix-mismatch"):
                load_catalog(root)

    def test_live_catalog_matches_order_and_policy(self):
        catalog = load_catalog(ROOT)
        order = yaml.safe_load((ROOT / "catalog/order.yaml").read_text(encoding="utf-8"))
        policy = json.loads((ROOT / "catalog/reference-exceptions.json").read_text(encoding="utf-8"))
        self.assertEqual([r["ID"] for r in catalog.tactics], order["tactics"])
        self.assertEqual([r["id"] for r in catalog.techniques], order["techniques"])
        self.assertEqual([dict(f) for f in catalog.reference_findings], sorted(policy["findings"], key=lambda f: (f["rule"], f["id"], f["field"], f["value"])))
