"""Tests for deterministic STIX 2.1 bundle export (ft3_tools.interop)."""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ft3_tools.__main__ import main as cli_main
from ft3_tools.catalog import CatalogError, load_catalog
from ft3_tools.interop import (
    FT3_PLATFORMS,
    FT3_STATIC_CREATED,
    FT3_STIX_NAMESPACE,
    STIX_FILENAME,
    export_stix_bundle,
    render_stix_bundle,
)
from tests.helpers import ROOT
from tests.test_catalog import SAMPLE_UUID_1, SAMPLE_UUID_2, make_tactic, make_technique, write_fixture


STIX_TS_RE = re.compile(r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.000Z\Z")


def _assert_valid_bundle(testcase: unittest.TestCase, bundle: dict) -> dict[str, dict]:
    testcase.assertEqual(bundle["type"], "bundle")
    testcase.assertTrue(bundle["id"].startswith("bundle--"))
    testcase.assertNotIn("spec_version", bundle)
    objects = bundle["objects"]
    testcase.assertIsInstance(objects, list)
    by_id: dict[str, dict] = {}
    for obj in objects:
        testcase.assertEqual(obj["spec_version"], "2.1")
        oid = obj["id"]
        testcase.assertNotIn(oid, by_id, f"duplicate STIX id {oid}")
        by_id[oid] = obj
        if obj["type"] == "marking-definition":
            testcase.assertNotIn("modified", obj)
            testcase.assertNotIn("revoked", obj)
            testcase.assertEqual(obj["definition_type"], "statement")
            testcase.assertRegex(obj["created"], STIX_TS_RE)
        else:
            testcase.assertRegex(obj["created"], STIX_TS_RE)
            testcase.assertRegex(obj["modified"], STIX_TS_RE)
            testcase.assertLessEqual(obj["created"], obj["modified"])

    for obj in objects:
        if "created_by_ref" in obj:
            testcase.assertIn(obj["created_by_ref"], by_id)
        for mref in obj.get("object_marking_refs", []):
            testcase.assertIn(mref, by_id)
            testcase.assertEqual(by_id[mref]["type"], "marking-definition")
        if obj["type"] == "relationship":
            testcase.assertIn(obj["source_ref"], by_id)
            testcase.assertIn(obj["target_ref"], by_id)
        if obj["type"] == "x-mitre-matrix":
            for tref in obj["tactic_refs"]:
                testcase.assertIn(tref, by_id)
                testcase.assertEqual(by_id[tref]["type"], "x-mitre-tactic")
    return by_id


class InteropStixTests(unittest.TestCase):
    def test_live_catalog_stix_bundle_valid_and_deterministic(self):
        cat = load_catalog(ROOT)
        b1 = render_stix_bundle(cat, tag="v1.0.0")
        b2 = render_stix_bundle(cat, tag="v1.0.0")
        self.assertEqual(b1, b2)
        self.assertTrue(b1.endswith(b"\n"))

        # Distinct release tag yields distinct bundle ID while keeping member objects identical (STIX 2.1 §3.6).
        b_next = render_stix_bundle(cat, tag="v1.1.0")
        self.assertNotEqual(json.loads(b1)["id"], json.loads(b_next)["id"])
        self.assertEqual(json.loads(b1)["objects"], json.loads(b_next)["objects"])

        # Namespace must never be STIX SCO namespace.
        self.assertNotEqual(str(FT3_STIX_NAMESPACE), "00abedb4-aa42-466c-9c01-fed23315a9b7")

        bundle = json.loads(b1.decode("utf-8"))
        by_id = _assert_valid_bundle(self, bundle)

        tactics = [o for o in by_id.values() if o["type"] == "x-mitre-tactic"]
        aps = [o for o in by_id.values() if o["type"] == "attack-pattern"]
        rels = [o for o in by_id.values() if o["type"] == "relationship"]
        matrices = [o for o in by_id.values() if o["type"] == "x-mitre-matrix"]
        self.assertEqual(len(tactics), len(cat.tactics))
        self.assertEqual(len(aps), len(cat.techniques))
        self.assertEqual(len(matrices), 1)
        self.assertEqual(matrices[0]["created"], FT3_STATIC_CREATED)
        self.assertEqual(matrices[0]["x_mitre_version"], "1.0")

        shortnames = {t["x_mitre_shortname"] for t in tactics}
        self.assertEqual(len(shortnames), len(tactics))

        # Verify authored UUIDv4 preservation, explicit bool is_sub, platforms, external_references[0],
        # and unresolved-tactic handling without dangling kill_chain_phases.
        unresolved = 0
        for row in cat.techniques:
            ap = by_id[row["stix_id"]]
            self.assertEqual(ap["external_references"][0], {"source_name": "ft3", "external_id": row["id"]})
            self.assertIs(ap["x_mitre_is_subtechnique"], row["is_sub-technique"] == "TRUE")
            self.assertEqual(ap["x_mitre_platforms"], list(FT3_PLATFORMS))
            self.assertEqual(ap["x_mitre_version"], "1.0")
            if row["detection"]:
                self.assertEqual(ap["x_mitre_detection"], row["detection"])
            else:
                self.assertNotIn("x_mitre_detection", ap)
            if "kill_chain_phases" in ap:
                self.assertEqual(ap["kill_chain_phases"][0]["kill_chain_name"], "ft3")
                self.assertIn(ap["kill_chain_phases"][0]["phase_name"], shortnames)
                self.assertNotIn("x_ft3_unresolved_tactic", ap)
            else:
                unresolved += 1
                self.assertEqual(ap["x_ft3_unresolved_tactic"], row["tactics"])

        expected_unresolved = sum(1 for f in cat.reference_findings if f["rule"] == "unknown-tactic")
        self.assertEqual(unresolved, expected_unresolved)
        expected_subs = sum(1 for r in cat.techniques if r["is_sub-technique"] == "TRUE")
        self.assertEqual(len(rels), expected_subs)

    def test_dynamic_unresolved_tactic_and_optional_fields_and_retired_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            tactic = make_tactic(ID="FTA001", name="Reconnaissance")
            t_ok = make_technique(id="FT001", uuid=SAMPLE_UUID_1, url="https://example.com/ft001", detection="Check logs")
            t_unres = make_technique(
                id="FT099",
                uuid=SAMPLE_UUID_2,
                name="Synthetic Orphan",
                tactics="Missing Tactic",
                url="",
                detection="",
            )
            write_fixture(
                root,
                tactics=[tactic],
                techniques=[t_ok, t_unres],
                exceptions=[
                    {"rule": "unknown-tactic", "id": "FT099", "field": "tactics", "value": "Missing Tactic"}
                ],
            )
            bundle = json.loads(render_stix_bundle(load_catalog(root), tag="v1.0.0").decode("utf-8"))
            by_id = _assert_valid_bundle(self, bundle)

            ap_ok = by_id[t_ok["stix_id"]]
            self.assertEqual(ap_ok["external_references"][0]["url"], "https://example.com/ft001")
            self.assertEqual(ap_ok["x_mitre_detection"], "Check logs")
            self.assertIs(ap_ok["x_mitre_is_subtechnique"], False)

            ap_unres = by_id[t_unres["stix_id"]]
            self.assertNotIn("url", ap_unres["external_references"][0])
            self.assertNotIn("x_mitre_detection", ap_unres)
            self.assertNotIn("kill_chain_phases", ap_unres)
            self.assertEqual(ap_unres["x_ft3_unresolved_tactic"], "Missing Tactic")

            # Unchanged catalog exported under a new tag keeps member objects identical (STIX 2.1 §3.6).
            bundle_next_tag = json.loads(render_stix_bundle(load_catalog(root), tag="v1.0.1").decode("utf-8"))
            self.assertEqual(bundle["objects"], bundle_next_tag["objects"])
            self.assertNotEqual(bundle["id"], bundle_next_tag["id"])

            # Content change alters bundle-- ID even under the same tag.
            t_ok_changed = make_technique(id="FT001", uuid=SAMPLE_UUID_1, url="https://example.com/ft001-v2", detection="Check logs")
            write_fixture(
                root,
                tactics=[tactic],
                techniques=[t_ok_changed, t_unres],
                exceptions=[
                    {"rule": "unknown-tactic", "id": "FT099", "field": "tactics", "value": "Missing Tactic"}
                ],
            )
            bundle2 = json.loads(render_stix_bundle(load_catalog(root), tag="v1.0.0").decode("utf-8"))
            self.assertNotEqual(bundle["id"], bundle2["id"])

            # Non-empty retired-uuids.json fails closed.
            (root / "catalog/techniques/FT099.yaml").unlink()
            write_fixture(
                root,
                tactics=[tactic],
                techniques=[t_ok],
                registry={
                    "schema_version": 1,
                    "retired": [
                        {
                            "id": "FT099",
                            "uuid": SAMPLE_UUID_2,
                            "status": "deprecated",
                            "date": "01/02/2027",
                            "reason": "Removed",
                            "replaced_by": [],
                        }
                    ],
                    "renumbered_ids": [],
                },
            )
            with self.assertRaisesRegex(CatalogError, "retired-uuids.json"):
                render_stix_bundle(load_catalog(root), tag="v1.0.0")

    def test_export_stix_cli_and_out_dir_safety(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            out_dir = base / "stix-out"
            with patch("sys.stdout", io.StringIO()):
                rc = cli_main(["export-stix", "--tag", "v1.0.0", "--out-dir", str(out_dir), "--root", str(ROOT)])
            self.assertEqual(rc, 0)
            stix_path = out_dir / STIX_FILENAME
            self.assertTrue(stix_path.is_file())
            bundle = json.loads(stix_path.read_text(encoding="utf-8"))
            _assert_valid_bundle(self, bundle)

            # Reject output directory inside repo root.
            with self.assertRaises(CatalogError):
                export_stix_bundle(ROOT, tag="v1.0.0", out_dir=ROOT / "stix-bad")
