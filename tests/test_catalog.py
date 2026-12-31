import functools
import json
import os
import shutil
import stat
import subprocess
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
    Registry,
    RenumberedIdEntry,
    RetiredEntry,
    _git_env,
    _parse_retired_uuids,
    _validate_registry,
    check_uuid_permanence,
    load_base_snapshot,
    load_catalog,
    verify_history_continuity,
)
from tests.helpers import ROOT, create_symlink_or_skip, os_without_nofollow


SAMPLE_UUID_1 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
SAMPLE_UUID_2 = "22222222-2222-4222-8222-222222222222"
SAMPLE_UUID_3 = "33333333-3333-4333-8333-333333333333"
SAMPLE_UUID_4 = "44444444-4444-4444-8444-444444444444"
SAMPLE_UUID_5 = "55555555-5555-4555-8555-555555555555"
EMPTY_REGISTRY = Registry(
    retired_by_uuid=MappingProxyType({}),
    renumbered_by_old_id=MappingProxyType({}),
)
_DEFAULT = object()


def canonical_json(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=True) + "\n").encode("utf-8")


def make_retired(tid: str, u: str, status: str = "deprecated", replaced_by: tuple[str, ...] = ()) -> RetiredEntry:
    return RetiredEntry(id=tid, uuid=u, status=status, date="02/01/2024", reason="r", replaced_by=tuple(sorted(replaced_by)))


def make_renumbered(old_id: str, u: str) -> RenumberedIdEntry:
    return RenumberedIdEntry(old_id=old_id, uuid=u, date="02/01/2024", reason="r")


@functools.lru_cache(maxsize=1)
def _local_git_env_vars() -> frozenset[str]:
    boot_env = {k: v for k, v in os.environ.items() if k in ("PATH", "PATHEXT", "SYSTEMROOT", "SystemRoot", "WINDIR", "TMP", "TEMP")}
    proc = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        env=boot_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return frozenset(line.strip() for line in proc.stdout.splitlines() if line.strip())


def _isolated_git_env() -> dict[str, str]:
    strip_vars = _local_git_env_vars()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in strip_vars and not k.startswith("GIT_CONFIG_")
    }
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    return env


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "master")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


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


def write_fixture(
    root: Path,
    *,
    tactics=None,
    techniques=None,
    order=None,
    exceptions=None,
    registry=_DEFAULT,
) -> None:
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
        order if order is not None else {"tactics": [t["ID"] for t in tactic_list], "techniques": [t["id"] for t in technique_list]},
    )
    (root / "catalog/reference-exceptions.json").write_text(
        json.dumps({"schema_version": 1, "findings": exceptions or []}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    reg_path = root / "catalog/retired-uuids.json"
    if registry is _DEFAULT:
        reg_path.write_bytes(canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []}))
    elif registry is None:
        reg_path.unlink(missing_ok=True)
    elif isinstance(registry, bytes):
        reg_path.write_bytes(registry)
    elif isinstance(registry, str):
        reg_path.write_text(registry, encoding="utf-8", newline="\n")
    else:
        reg_path.write_bytes(canonical_json(registry))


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
        self.assertEqual(check_uuid_permanence({}, base, {}, {}, {}, {}), ["empty baseline technique set"])
        self.assertEqual(check_uuid_permanence(base, {}, {}, {}, {}, {}), ["empty current technique set"])
        self.assertEqual(check_uuid_permanence(base, base, {}, {}, {}, {}), [])
        # Valid ID renumbering requires an explicit renumbered_ids entry
        renumbered = {"FT001": SAMPLE_UUID_1, "FT056": SAMPLE_UUID_2}
        self.assertTrue(check_uuid_permanence(base, renumbered, {}, {}, {}, {}))
        renum_entry = RenumberedIdEntry(
            old_id="FT002", uuid=SAMPLE_UUID_2, date="02/01/2024", reason="Renumbered to FT056",
        )
        self.assertEqual(check_uuid_permanence(base, renumbered, {}, {"FT002": renum_entry}, {}, {}), [])
        # Same-ID replacement, swap, and removal fail
        self.assertTrue(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_2, "FT002": SAMPLE_UUID_1}, {}, {}, {}, {}))
        self.assertTrue(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {}, {}, {}, {}))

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
        raw_reg = (ROOT / "catalog/retired-uuids.json").read_bytes()
        parsed_reg = json.loads(raw_reg.decode("utf-8"))
        self.assertEqual(raw_reg, canonical_json(parsed_reg))
        self.assertEqual(parsed_reg["schema_version"], 1)

    def test_load_catalog_exercises_registry(self):
        # Missing registry fails load_catalog() unconditionally.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, registry=None)
            with self.assertRaisesRegex(CatalogError, "cannot read file"):
                load_catalog(root)

        # Symlinked registry fails load_catalog().
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "pub"
            write_fixture(root)
            outside = Path(temp) / "reg.json"
            outside.write_bytes(canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []}))
            (root / "catalog/retired-uuids.json").unlink()
            create_symlink_or_skip(self, root / "catalog/retired-uuids.json", outside)
            with self.assertRaisesRegex(CatalogError, "symlink"):
                load_catalog(root)

        # Valid populated registry loads through load_catalog().
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                registry={
                    "schema_version": 1,
                    "retired": [
                        {
                            "id": "FT002", "uuid": SAMPLE_UUID_2, "status": "revoked",
                            "date": "02/01/2024", "reason": "Split", "replaced_by": [SAMPLE_UUID_1],
                        }
                    ],
                    "renumbered_ids": [
                        {
                            "old_id": "FT003", "uuid": SAMPLE_UUID_1, "date": "02/01/2024", "reason": "Moved",
                        }
                    ],
                },
            )
            cat = load_catalog(root)
            self.assertIn(SAMPLE_UUID_2, cat.registry.retired_by_uuid)
            self.assertIn("FT003", cat.registry.renumbered_by_old_id)

        # Cross-set overlap fails load_catalog().
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(
                root,
                registry={
                    "schema_version": 1,
                    "retired": [
                        {
                            "id": "FT001", "uuid": SAMPLE_UUID_2, "status": "deprecated",
                            "date": "02/01/2024", "reason": "Dup ID", "replaced_by": [],
                        }
                    ],
                    "renumbered_ids": [],
                },
            )
            with self.assertRaisesRegex(CatalogError, "overlapping IDs"):
                load_catalog(root)

    def test_parent_invariants_cannot_be_allowlisted_and_empty_catalog_allowed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            exc = {"rule": "unknown-parent", "id": "FT001.001", "field": "sub-technique of", "value": "FT001"}
            write_fixture(
                root,
                techniques=[
                    make_technique(
                        id="FT001.001",
                        uuid=SAMPLE_UUID_2,
                        **{"is_sub-technique": "TRUE", "sub-technique of": "FT001"},
                    )
                ],
                exceptions=[exc],
            )
            with self.assertRaisesRegex(CatalogError, "unknown-parent"):
                load_catalog(root)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root, techniques=[], order={"tactics": ["FTA001"], "techniques": []})
            cat = load_catalog(root)
            self.assertEqual(cat.techniques, ())

    def test_retired_registry_strict_parsing_and_reason_rules(self):
        base_ret = {
            "id": "FT002", "uuid": SAMPLE_UUID_2, "status": "deprecated",
            "date": "02/01/2024", "reason": "No longer relevant", "replaced_by": [],
        }
        base_ren = {
            "old_id": "FT003", "uuid": SAMPLE_UUID_3, "date": "02/01/2024", "reason": "Moved to FT004",
        }
        # Insignificant whitespace / missing trailing newline allowed by semantic parser.
        compact = json.dumps({"schema_version": 1, "retired": [base_ret], "renumbered_ids": [base_ren]}).encode("utf-8")
        reg = _parse_retired_uuids(compact, "compact.json")
        self.assertIn(SAMPLE_UUID_2, reg.retired_by_uuid)
        self.assertIn("FT003", reg.renumbered_by_old_id)

        bad_payloads = [
            b'\xef\xbb\xbf{"schema_version": 1, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": 1,\r\n "retired": [], "renumbered_ids": []}',
            b'{"schema_version": 0, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": 2, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": true, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": 1.0, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": 1, "schema_version": 1, "retired": [], "renumbered_ids": []}',
            b'{"retired": [], "schema_version": 1, "renumbered_ids": []}',
            b'{"schema_version": 1, "retired": [], "renumbered_ids": [], "extra": NaN}',
            b'{"schema_version": NaN, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": Infinity, "retired": [], "renumbered_ids": []}',
            b'{"schema_version": -Infinity, "retired": [], "renumbered_ids": []}',
            # Wrong entry key order
            canonical_json({"schema_version": 1, "retired": [{k: base_ret[k] for k in ("uuid", "id", "status", "date", "reason", "replaced_by")}], "renumbered_ids": []}),
            # Unsorted retired entries
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "id": "FT010"}, {**base_ret, "id": "FT002", "uuid": SAMPLE_UUID_3}], "renumbered_ids": []}),
            # Unsorted renumbered_ids
            canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": [{**base_ren, "old_id": "FT010"}, {**base_ren, "old_id": "FT003"}]}),
            # Duplicate retired uuid / id
            canonical_json({"schema_version": 1, "retired": [base_ret, {**base_ret, "id": "FT009"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "uuid": SAMPLE_UUID_2}, {**base_ret, "uuid": SAMPLE_UUID_3}], "renumbered_ids": []}),
            # Duplicate renumbered old_id
            canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": [base_ren, {**base_ren, "uuid": SAMPLE_UUID_4}]}),
            # deprecated with replaced_by; revoked without replaced_by; unsorted/dup replaced_by
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "replaced_by": [SAMPLE_UUID_1]}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": []}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": [SAMPLE_UUID_1, SAMPLE_UUID_3]}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "status": "revoked", "replaced_by": [SAMPLE_UUID_1, SAMPLE_UUID_1]}], "renumbered_ids": []}),
            # Invalid formula-prefix reasons
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "reason": "=SUM(1,2)"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "reason": "  leading"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "reason": "trailing  "}], "renumbered_ids": []}),
            # Field-level type/format errors
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "id": "BAD"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "uuid": "not-a-uuid"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "status": "deleted"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "date": "02/30/2024"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "replaced_by": "not-a-list"}], "renumbered_ids": []}),
            canonical_json({"schema_version": 1, "retired": [{**base_ret, "reason": 123}], "renumbered_ids": []}),
            # Lone surrogate in reason
            ('{"schema_version": 1, "retired": [{"id": "FT002", "uuid": "' + SAMPLE_UUID_2 + '", "status": "deprecated", "date": "02/01/2024", "reason": "\\ud800", "replaced_by": []}], "renumbered_ids": []}\n').encode("utf-8"),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload[:80]):
                with self.assertRaises(CatalogError):
                    _parse_retired_uuids(payload, "bad.json")

        # All line-break / control characters rejected in leading, embedded, and trailing positions.
        for ch in ("\r", "\n", "\x00", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\u0085", "\u2028", "\u2029"):
            for pos, reason in (("lead", ch + "ok"), ("mid", "a" + ch + "b"), ("trail", "ok" + ch)):
                with self.subTest(ch=repr(ch), pos=pos):
                    payload = canonical_json({"schema_version": 1, "retired": [{**base_ret, "reason": reason}], "renumbered_ids": []})
                    with self.assertRaises(CatalogError):
                        _parse_retired_uuids(payload, "reason.json")

        # Strict JSON constants also rejected in reference-exceptions.json.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture(root)
            for token in ("NaN", "Infinity", "-Infinity"):
                (root / "catalog/reference-exceptions.json").write_text(
                    f'{{"schema_version": {token}, "findings": []}}\n', encoding="utf-8", newline="\n"
                )
                with self.assertRaisesRegex(CatalogError, "invalid JSON constant"):
                    load_catalog(root)

    def test_registry_graph_disjointness_and_cycles(self):
        active = {"FT001": SAMPLE_UUID_1}
        # Disjointness & dangling checks
        for label, ret_map, ren_map, expected in (
            ("active/retired uuid overlap", {SAMPLE_UUID_1: make_retired("FT002", SAMPLE_UUID_1)}, {}, "still active"),
            ("active/retired id overlap", {SAMPLE_UUID_2: make_retired("FT001", SAMPLE_UUID_2)}, {}, "overlapping IDs"),
            ("active/renumbered id overlap", {}, {"FT001": make_renumbered("FT001", SAMPLE_UUID_1)}, "overlapping IDs"),
            ("retired/renumbered id overlap", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2)}, {"FT002": make_renumbered("FT002", SAMPLE_UUID_1)}, "overlapping IDs"),
            ("dangling renumbered uuid", {}, {"FT002": make_renumbered("FT002", SAMPLE_UUID_3)}, "unknown uuid"),
            ("dangling replaced_by", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3,))}, {}, "unknown uuid"),
            # Cycles: self, 2-node, 3-node, branching
            ("self cycle", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_2,))}, {}, "cycle"),
            ("2-node cycle", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3,)), SAMPLE_UUID_3: make_retired("FT003", SAMPLE_UUID_3, "revoked", (SAMPLE_UUID_2,))}, {}, "cycle"),
            ("3-node cycle", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3,)), SAMPLE_UUID_3: make_retired("FT003", SAMPLE_UUID_3, "revoked", (SAMPLE_UUID_4,)), SAMPLE_UUID_4: make_retired("FT004", SAMPLE_UUID_4, "revoked", (SAMPLE_UUID_2,))}, {}, "cycle"),
            ("branching cycle", {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_1, SAMPLE_UUID_3)), SAMPLE_UUID_3: make_retired("FT003", SAMPLE_UUID_3, "revoked", (SAMPLE_UUID_4,)), SAMPLE_UUID_4: make_retired("FT004", SAMPLE_UUID_4, "revoked", (SAMPLE_UUID_3,))}, {}, "cycle"),
        ):
            with self.subTest(case=label):
                with self.assertRaisesRegex(CatalogError, expected):
                    _validate_registry(active, Registry(MappingProxyType(ret_map), MappingProxyType(ren_map)), "test")

        # Valid diamond and revoked -> deprecated leaf
        diamond = {
            SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3, SAMPLE_UUID_4)),
            SAMPLE_UUID_3: make_retired("FT003", SAMPLE_UUID_3, "revoked", (SAMPLE_UUID_5,)),
            SAMPLE_UUID_4: make_retired("FT004", SAMPLE_UUID_4, "revoked", (SAMPLE_UUID_5,)),
            SAMPLE_UUID_5: make_retired("FT005", SAMPLE_UUID_5, "deprecated"),
        }
        _validate_registry(active, Registry(MappingProxyType(diamond), MappingProxyType({})), "diamond")

        # 2,000-node iterative chain (would blow Python's default recursion limit of 1000).
        chain: dict[str, RetiredEntry] = {}
        uuids = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(1, 2001)]
        for idx, u in enumerate(uuids):
            tid = f"FT{idx // 1000:03d}.{idx % 1000:03d}"
            if idx + 1 < len(uuids):
                chain[u] = make_retired(tid, u, "revoked", (uuids[idx + 1],))
            else:
                chain[u] = make_retired(tid, u, "deprecated")
        _validate_registry({"FT999": SAMPLE_UUID_1}, Registry(MappingProxyType(chain), MappingProxyType({})), "chain")

    def test_check_uuid_permanence_lifecycle_rules(self):
        base = {"FT001": SAMPLE_UUID_1, "FT002": SAMPLE_UUID_2}
        # Split (revoked -> 2 fresh UUIDs) and merge (revoked -> 1 fresh UUID) succeed.
        split_curr = {"FT001": SAMPLE_UUID_1, "FT003": SAMPLE_UUID_3, "FT004": SAMPLE_UUID_4}
        split_ret = {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3, SAMPLE_UUID_4))}
        self.assertEqual(check_uuid_permanence(base, split_curr, split_ret, {}, {}, {}), [])
        merge_curr = {"FT003": SAMPLE_UUID_3}
        merge_ret = {
            SAMPLE_UUID_1: make_retired("FT001", SAMPLE_UUID_1, "revoked", (SAMPLE_UUID_3,)),
            SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_3,)),
        }
        self.assertEqual(check_uuid_permanence(base, merge_curr, merge_ret, {}, {}, {}), [])

        # Reject revoked successor that is existing active, previously retired, retired in same PR, or empty.
        old_dep = {SAMPLE_UUID_5: make_retired("FT005", SAMPLE_UUID_5, "deprecated")}
        v_active = check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_1,))}, {}, {}, {})
        self.assertTrue(any("not a newly minted UUID" in v for v in v_active))
        v_old = check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {**old_dep, SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_5,))}, {}, old_dep, {})
        self.assertTrue(any("not active" in v or "not a newly minted UUID" in v for v in v_old))
        same_pr_ret = {
            SAMPLE_UUID_1: make_retired("FT001", SAMPLE_UUID_1, "deprecated"),
            SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", (SAMPLE_UUID_1,)),
        }
        v_same = check_uuid_permanence(base, {"FT003": SAMPLE_UUID_3}, same_pr_ret, {}, {}, {})
        self.assertTrue(any("not active" in v for v in v_same))
        v_empty_succ = check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2, "revoked", ())}, {}, {}, {})
        self.assertTrue(any("missing replaced_by" in v for v in v_empty_succ))

        # Successor renumbering in a subsequent PR stays valid; double renumber & renumber-then-retire work.
        split_renum = {"FT003": make_renumbered("FT003", SAMPLE_UUID_3)}
        self.assertEqual(
            check_uuid_permanence(split_curr, {"FT001": SAMPLE_UUID_1, "FT005": SAMPLE_UUID_3, "FT004": SAMPLE_UUID_4}, split_ret, split_renum, split_ret, {}),
            [],
        )
        # Double renumber FT002 -> FT010 -> FT020
        r1 = {"FT002": make_renumbered("FT002", SAMPLE_UUID_2)}
        self.assertEqual(check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1, "FT010": SAMPLE_UUID_2}, {}, r1, {}, {}), [])
        r2 = {**r1, "FT010": make_renumbered("FT010", SAMPLE_UUID_2)}
        self.assertEqual(check_uuid_permanence({"FT001": SAMPLE_UUID_1, "FT010": SAMPLE_UUID_2}, {"FT001": SAMPLE_UUID_1, "FT020": SAMPLE_UUID_2}, {}, r2, {}, r1), [])
        # Renumber-then-retire across PRs succeeds; same-PR renumber+retire fails.
        ret_final = {SAMPLE_UUID_2: make_retired("FT020", SAMPLE_UUID_2, "deprecated")}
        self.assertEqual(check_uuid_permanence({"FT001": SAMPLE_UUID_1, "FT020": SAMPLE_UUID_2}, {"FT001": SAMPLE_UUID_1}, ret_final, r2, {}, r2), [])
        v_both = check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {SAMPLE_UUID_2: make_retired("FT002", SAMPLE_UUID_2)}, r1, {}, {})
        self.assertTrue(any("not active" in v for v in v_both))

        # Fabricated entries, wrong-UUID retirement, and append-only tampering (both retired & renumbered) fail.
        self.assertTrue(any("fabricated" in v for v in check_uuid_permanence(base, base, {SAMPLE_UUID_3: make_retired("FT003", SAMPLE_UUID_3)}, {}, {}, {})))
        self.assertTrue(any("fabricated" in v for v in check_uuid_permanence(base, base, {SAMPLE_UUID_3: make_retired("FT002", SAMPLE_UUID_3)}, {}, {}, {})))
        self.assertTrue(any("fabricated" in v for v in check_uuid_permanence(base, base, {}, {"FT003": make_renumbered("FT003", SAMPLE_UUID_3)}, {}, {})))
        self.assertTrue(any("still active" in v for v in check_uuid_permanence(base, base, {}, {"FT002": make_renumbered("FT002", SAMPLE_UUID_2)}, {}, {})))
        self.assertTrue(any("not active" in v for v in check_uuid_permanence(base, {"FT001": SAMPLE_UUID_1}, {}, {"FT002": make_renumbered("FT002", SAMPLE_UUID_2)}, {}, {})))
        self.assertTrue(any("modified or removed" in v for v in check_uuid_permanence({"FT001": SAMPLE_UUID_1}, {"FT001": SAMPLE_UUID_1}, {}, {}, old_dep, {})))
        tampered_dep = {SAMPLE_UUID_5: RetiredEntry(id="FT005", uuid=SAMPLE_UUID_5, status="deprecated", date="02/01/2024", reason="edited", replaced_by=())}
        self.assertTrue(any("modified or removed" in v for v in check_uuid_permanence({"FT001": SAMPLE_UUID_1}, {"FT001": SAMPLE_UUID_1}, tampered_dep, {}, old_dep, {})))
        self.assertTrue(any("modified or removed" in v for v in check_uuid_permanence({"FT001": SAMPLE_UUID_1}, {"FT001": SAMPLE_UUID_1}, {}, {}, {}, r1)))
        tampered_ren = {"FT002": RenumberedIdEntry(old_id="FT002", uuid=SAMPLE_UUID_2, date="02/01/2024", reason="edited")}
        self.assertTrue(any("modified or removed" in v for v in check_uuid_permanence({"FT001": SAMPLE_UUID_1}, {"FT001": SAMPLE_UUID_1}, {}, tampered_ren, {}, r1)))

    def test_load_base_snapshot_validation_and_git_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            _init_git_repo(repo)
            tech = make_technique(id="FT001", uuid=SAMPLE_UUID_1)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([tech]))
            c_no_reg = _commit_all(repo, "no registry")

            with self.assertRaisesRegex(CatalogError, "missing baseline registry"):
                load_base_snapshot(repo, c_no_reg)
            snap = load_base_snapshot(repo, c_no_reg, allow_missing_registry=True)
            self.assertEqual(snap.by_id, MappingProxyType({"FT001": SAMPLE_UUID_1}))
            self.assertEqual(snap.registry, EMPTY_REGISTRY)

            # Ref injection & subdirectory root rejected.
            for bad_ref in ("-bad", "HEAD:FT3_Techniques.json", "HEAD\n", ""):
                with self.assertRaisesRegex(CatalogError, "invalid git ref"):
                    load_base_snapshot(repo, bad_ref, allow_missing_registry=True)
            sub = repo / "sub"
            sub.mkdir()
            with self.assertRaisesRegex(CatalogError, "toplevel"):
                load_base_snapshot(sub, c_no_reg, allow_missing_registry=True)

            # Add valid registry and verify default strict load.
            (repo / "catalog").mkdir()
            (repo / "catalog/retired-uuids.json").write_bytes(
                canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []})
            )
            c_ok = _commit_all(repo, "with registry")
            self.assertEqual(load_base_snapshot(repo, c_ok).commit, c_ok)

            # Inherited foreign git env vars (incl. GIT_CONFIG_*), real graft file, and custom replace namespace are neutralized.
            fake_tech = make_technique(id="FT001", uuid=SAMPLE_UUID_2)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([fake_tech]))
            c_replace = _commit_all(repo, "replacement target")
            _git(repo, "replace", c_ok, c_replace)
            _git(repo, "update-ref", f"refs/custom-replace/{c_ok}", c_replace)
            real_graft = Path(temp) / "real-grafts"
            real_graft.write_text(f"{c_ok}\n", encoding="utf-8")
            other = Path(temp) / "other"
            _init_git_repo(other)
            with patch.dict(
                os.environ,
                {
                    "GIT_DIR": str(other / ".git"),
                    "GIT_INDEX_FILE": str(other / "idx"),
                    "GIT_GRAFT_FILE": str(real_graft),
                    "GIT_REPLACE_REF_BASE": "refs/custom-replace/",
                    "GIT_CONFIG_GLOBAL": str(real_graft),
                    "GIT_CONFIG_SYSTEM": str(real_graft),
                },
            ):
                cleaned_env = _git_env()
                self.assertNotIn("GIT_CONFIG_GLOBAL", cleaned_env)
                self.assertNotIn("GIT_CONFIG_SYSTEM", cleaned_env)
                self.assertEqual(load_base_snapshot(repo, c_ok).by_id["FT001"], SAMPLE_UUID_1)

            # Real $GIT_DIR/info/grafts fails closed even when Python cwd != repo (both load_base_snapshot and verify_history_continuity).
            grafts = repo / ".git/info/grafts"
            grafts.parent.mkdir(parents=True, exist_ok=True)
            grafts.write_text(f"{c_ok}\n", encoding="utf-8")
            old_cwd = os.getcwd()
            try:
                os.chdir(other)
                with self.assertRaisesRegex(CatalogError, "info/grafts"):
                    load_base_snapshot(repo, c_ok)
                with self.assertRaisesRegex(CatalogError, "info/grafts"):
                    verify_history_continuity(repo, None, c_ok)
            finally:
                os.chdir(old_cwd)
            # Inaccessible info/grafts (non-FileNotFoundError) also fails closed.
            real_lstat = os.lstat

            def deny_grafts(path):
                if str(path).replace("\\", "/").endswith("/info/grafts"):
                    raise PermissionError("denied")
                return real_lstat(path)

            with patch("ft3_tools.catalog.os.lstat", side_effect=deny_grafts):
                with self.assertRaisesRegex(CatalogError, "cannot inspect info/grafts"):
                    load_base_snapshot(repo, c_ok)
            grafts.unlink()

            # Unexpected multi-line / relative output from rev-parse --path-format=absolute fails closed.
            with patch("ft3_tools.catalog._run_git", side_effect=[str(repo), "error: unknown option\ninfo/grafts"]):
                with self.assertRaisesRegex(CatalogError, "unexpected git grafts path"):
                    load_base_snapshot(repo, c_ok)

            # Non-directory catalog entry rejected.
            shutil.rmtree(repo / "catalog")
            (repo / "catalog").write_text("file\n", encoding="utf-8")
            c_bad_cat = _commit_all(repo, "catalog file")
            with self.assertRaisesRegex(CatalogError, "directory tree"):
                load_base_snapshot(repo, c_bad_cat, allow_missing_registry=True)

            # Symlink FT3_Techniques.json rejected (recorded directly in git index mode 120000).
            (repo / "catalog").unlink()
            (repo / "catalog").mkdir()
            (repo / "catalog/retired-uuids.json").write_bytes(canonical_json({"schema_version": 1, "retired": [], "renumbered_ids": []}))
            _git(repo, "rm", "--cached", "catalog")
            _git(repo, "add", "catalog/retired-uuids.json")
            blob_sha = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"], cwd=repo, env=_isolated_git_env(),
                input=b"target.json", capture_output=True, check=True,
            ).stdout.decode("ascii").strip()
            _git(repo, "update-index", "--cacheinfo", f"120000,{blob_sha},FT3_Techniques.json")
            tree = _git(repo, "write-tree")
            c_sym = _git(repo, "commit-tree", tree, "-m", "symlink tech")
            with self.assertRaisesRegex(CatalogError, "regular git blob"):
                load_base_snapshot(repo, c_sym)

            # Symlink catalog/retired-uuids.json rejected even when allow_missing_registry=True.
            _git(repo, "update-index", "--cacheinfo", f"100644,{_git(repo, 'rev-parse', f'{c_ok}:FT3_Techniques.json')},FT3_Techniques.json")
            _git(repo, "update-index", "--cacheinfo", f"120000,{blob_sha},catalog/retired-uuids.json")
            tree_reg = _git(repo, "write-tree")
            c_sym_reg = _git(repo, "commit-tree", tree_reg, "-m", "symlink reg")
            with self.assertRaisesRegex(CatalogError, "regular git blob"):
                load_base_snapshot(repo, c_sym_reg, allow_missing_registry=True)

            # Record/parent negative fixtures inside load_base_snapshot.
            bad_rows = [
                ("embedded cr", [make_technique(description="a\rb")], "control characters"),
                ("embedded nul", [make_technique(description="a\x00b")], "control characters"),
                ("formula prefix", [make_technique(name="=1+2")], "formula prefix"),
                ("non-string", [make_technique(url=123)], "must be a string"),
                ("blank description", [make_technique(description="   \n")], "non-empty"),
                ("untrimmed name", [make_technique(name="Example ")], "trimmed"),
                ("bad domain", [make_technique(domain="other")], "domain must be ft3"),
                ("bad version", [make_technique(version="V.2")], "version must be V.1"),
                ("bad uuid", [make_technique(uuid="not-uuid", stix_id="attack-pattern--not-uuid")], "UUIDv4"),
                ("wrong stix_id", [make_technique(stix_id=f"attack-pattern--{SAMPLE_UUID_2}")], "stix_id must be"),
                ("invalid date", [make_technique(created="02/30/2024")], "invalid created date"),
                ("reversed dates", [make_technique(created="05/01/2024", last_modified="04/01/2024")], "must not be after"),
                ("mismatched flag", [make_technique(**{"is_sub-technique": "TRUE"})], "is_sub-technique must be FALSE"),
                ("unexpected parent", [make_technique(**{"sub-technique of": "FT999"})], "unexpected-parent"),
                ("missing parent", [make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "TRUE", "sub-technique of": ""})], "missing-parent"),
                ("unknown parent", [make_technique(id="FT001.001", uuid=SAMPLE_UUID_2, **{"is_sub-technique": "TRUE", "sub-technique of": "FT001"})], "unknown-parent"),
                ("parent prefix mismatch", [make_technique(id="FT001", uuid=SAMPLE_UUID_1), make_technique(id="FT002", uuid=SAMPLE_UUID_2), make_technique(id="FT001.001", uuid=SAMPLE_UUID_3, **{"is_sub-technique": "TRUE", "sub-technique of": "FT002"})], "parent-prefix-mismatch"),
                ("duplicate id", [make_technique(id="FT001", uuid=SAMPLE_UUID_1), make_technique(id="FT001", uuid=SAMPLE_UUID_2)], "duplicate technique ID"),
                ("duplicate uuid", [make_technique(id="FT001", uuid=SAMPLE_UUID_1), make_technique(id="FT002", uuid=SAMPLE_UUID_1)], "duplicate uuid"),
                ("missing key", [{k: v for k, v in make_technique().items() if k != "url"}], "missing fields"),
                ("extra key", [{**make_technique(), "extra": "x"}], "unknown fields"),
            ]
            for label, rows, expected in bad_rows:
                with self.subTest(case=label):
                    repo_b = Path(temp) / f"bad-{label.replace(' ', '_')}"
                    _init_git_repo(repo_b)
                    (repo_b / "FT3_Techniques.json").write_bytes(canonical_json(rows))
                    c_b = _commit_all(repo_b, label)
                    with self.assertRaisesRegex(CatalogError, expected):
                        load_base_snapshot(repo_b, c_b, allow_missing_registry=True)

            # Lone surrogate & NaN in baseline JSON.
            for label, raw_bytes, expected in (
                ("lone surrogate", canonical_json([make_technique()]).replace(b'"Example"', b'"\\ud800"'), "valid UTF-8"),
                ("NaN", b"NaN\n", "invalid JSON constant"),
            ):
                with self.subTest(case=label):
                    repo_b = Path(temp) / f"raw-{label.replace(' ', '_')}"
                    _init_git_repo(repo_b)
                    (repo_b / "FT3_Techniques.json").write_bytes(raw_bytes)
                    c_b = _commit_all(repo_b, label)
                    with self.assertRaisesRegex(CatalogError, expected):
                        load_base_snapshot(repo_b, c_b, allow_missing_registry=True)

    def test_verify_history_continuity_fixtures_and_live_repo(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "hist"
            _init_git_repo(repo)
            legacy_row = {k: v for k, v in make_technique().items() if k != "uuid"}
            # 22-key legacy commit + duplicate-ID UUID-less commit pass.
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([legacy_row]))
            c1 = _commit_all(repo, "legacy 22")
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([legacy_row, dict(legacy_row)]))
            c2 = _commit_all(repo, "dup id legacy")
            self.assertEqual(verify_history_continuity(repo, None, c2), [])

            # UUID-bearing commits: linear same-ID replacement produces violation.
            t1 = make_technique(id="FT001", uuid=SAMPLE_UUID_1)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([t1]))
            c3 = _commit_all(repo, "uuid v1")
            t1_swap = make_technique(id="FT001", uuid=SAMPLE_UUID_2)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([t1_swap]))
            c4 = _commit_all(repo, "uuid replaced")
            violations = verify_history_continuity(repo, c3, c4)
            self.assertTrue(any("uuid changed" in v for v in violations))

            # Merge-commit second-parent UUID swap detected.
            _git(repo, "checkout", "-b", "side", c3)
            t2 = make_technique(id="FT002", uuid=SAMPLE_UUID_2)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([t1, t2]))
            c_side = _commit_all(repo, "side add FT002")
            _git(repo, "checkout", "master")
            _git(repo, "reset", "--hard", c3)
            (repo / "FT3_Techniques.json").write_bytes(canonical_json([t1, make_technique(id="FT002", uuid=SAMPLE_UUID_3)]))
            _commit_all(repo, "main add FT002 diff uuid")
            _git(repo, "merge", "--no-ff", "--no-commit", "-s", "ours", c_side)
            c_merge = _commit_all(repo, "merge ours")
            merge_violations = verify_history_continuity(repo, c3, c_merge)
            self.assertTrue(any(c_side in v and "uuid changed" in v for v in merge_violations))

            # Dropping uuid relative to a UUID-bearing parent produces a violation.
            r_drop = Path(temp) / "drop-uuid"
            _init_git_repo(r_drop)
            (r_drop / "FT3_Techniques.json").write_bytes(canonical_json([t1]))
            cd1 = _commit_all(r_drop, "with uuid")
            (r_drop / "FT3_Techniques.json").write_bytes(canonical_json([legacy_row]))
            cd2 = _commit_all(r_drop, "without uuid")
            self.assertTrue(any("dropped uuid field" in v for v in verify_history_continuity(r_drop, cd1, cd2)))

            # Fail-closed cases: dup ID (distinct UUIDs), dup UUID (distinct IDs), mixed UUID/non-UUID, missing blob, NaN, non-ancestor, shallow.
            for label, payload, expected in (
                ("dup id uuid-bearing", canonical_json([t1, make_technique(id="FT001", uuid=SAMPLE_UUID_2)]), "duplicate technique id"),
                ("dup uuid uuid-bearing", canonical_json([t1, make_technique(id="FT002", uuid=SAMPLE_UUID_1)]), "duplicate uuid"),
                ("mixed uuid", canonical_json([t1, legacy_row]), "invalid or missing UUIDv4"),
                ("nan json", b"[NaN]\n", "invalid JSON constant"),
            ):
                with self.subTest(case=label):
                    r_bad = Path(temp) / f"fc-{label.replace(' ', '_')}"
                    _init_git_repo(r_bad)
                    (r_bad / "FT3_Techniques.json").write_bytes(payload)
                    cb = _commit_all(r_bad, label)
                    with self.assertRaisesRegex(CatalogError, expected):
                        verify_history_continuity(r_bad, None, cb)

            r_miss = Path(temp) / "fc-missing"
            _init_git_repo(r_miss)
            (r_miss / "README.md").write_text("hi\n", encoding="utf-8")
            cm = _commit_all(r_miss, "no tech")
            with self.assertRaisesRegex(CatalogError, "missing historical techniques blob"):
                verify_history_continuity(r_miss, None, cm)

            # Non-ancestor start_ref fails closed with clear message.
            with self.assertRaisesRegex(CatalogError, "not an ancestor"):
                verify_history_continuity(repo, c4, c1)

            # Shallow repository fails closed (use portable file:// URI via Path.resolve().as_uri()).
            shallow = Path(temp) / "shallow"
            _git(Path(temp), "clone", "--depth=1", repo.resolve().as_uri(), str(shallow))
            with self.assertRaisesRegex(CatalogError, "shallow"):
                verify_history_continuity(shallow, None, "HEAD")
