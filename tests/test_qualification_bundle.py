"""The evidence folder check that runs before release-qualification receipts are uploaded."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check-qualification-bundle.py"
spec = importlib.util.spec_from_file_location("check_qualification_bundle", SCRIPT)
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


class QualificationBundleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "evidence"
        self.folder.mkdir()
        self.receipt = {"gate": "tests", "result": "PASS", "source_commit": "a" * 40, "artifacts": {}}
        self.write("tests.json", self.receipt)
        self.record = {"source_commit": "a" * 40, "artifacts": {}, "supported_activation": [],
                       "gates": {"tests": {"status": "PASS", "receipt": "tests.json",
                                           "sha256": self.digest("tests.json")},
                                 "production_routine_72h": {"status": "PENDING"}}}
        self.write("release.json", self.record)

    def write(self, name, value):
        (self.folder / name).write_text(json.dumps(value))

    def digest(self, name):
        return hashlib.sha256((self.folder / name).read_bytes()).hexdigest()

    def problems(self):
        return bundle.problems_in(self.folder)

    def test_a_good_folder_has_no_problems(self):
        self.assertEqual(self.problems(), [])
        self.assertEqual(bundle.privacy_problems(self.folder), [])

    def test_release_json_is_required(self):
        (self.folder / "release.json").unlink()
        self.assertIn("release.json is missing", self.problems())

    def test_only_plain_json_files_directly_in_the_folder(self):
        (self.folder / "notes.txt").write_text("x")
        (self.folder / ".hidden.json").write_text("{}")
        (self.folder / "sub").mkdir()
        os.symlink(self.folder / "tests.json", self.folder / "link.json")
        text = "\n".join(self.problems())
        for expected in ("notes.txt is not a .json file", ".hidden.json is not a .json file",
                         "sub is a subfolder", "link.json is a link"):
            self.assertIn(expected, text)

    def test_broken_json_is_reported(self):
        (self.folder / "tests.json").write_text("{not json")
        self.assertIn("tests.json is not valid JSON", self.problems())

    def test_receipt_must_exist_and_match_its_checksum(self):
        self.write("tests.json", dict(self.receipt, result="FAIL"))
        self.assertIn("gate tests: tests.json does not match the sha256 in release.json", self.problems())
        self.record["gates"]["tests"]["receipt"] = "../outside.json"
        self.write("release.json", self.record)
        self.assertTrue(any("is not a file in this folder" in p for p in self.problems()))

    def test_unreferenced_files_are_refused(self):
        self.write("extra.json", {})
        self.assertIn("extra.json is not named by any PASS gate in release.json; remove it", self.problems())

    def test_source_commit_must_be_a_full_commit_id(self):
        self.record["source_commit"] = "abc123"
        self.write("release.json", self.record)
        self.assertIn("release.json needs source_commit: the full 40-character commit id", self.problems())

    def test_private_names_are_caught_by_the_privacy_scan(self):
        # Built from parts so this test file itself stays clean for the source privacy scan.
        self.write("tests.json", dict(self.receipt, host="m" + "s01"))
        self.record["gates"]["tests"]["sha256"] = self.digest("tests.json")
        self.write("release.json", self.record)
        self.assertEqual(self.problems(), [])
        self.assertTrue(bundle.privacy_problems(self.folder))

    def test_command_line(self):
        cwd = self.folder.parent
        ok = subprocess.run([sys.executable, str(SCRIPT), "evidence"], cwd=cwd, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("QUALIFICATION_BUNDLE OK", ok.stdout)
        outside = subprocess.run([sys.executable, str(SCRIPT), str(self.folder)], cwd=ROOT, capture_output=True,
                                 text=True)
        self.assertEqual(outside.returncode, 1)
        self.assertIn("outside the current folder", outside.stdout)
        (self.folder / "release.json").unlink()
        bad = subprocess.run([sys.executable, str(SCRIPT), "evidence"], cwd=cwd, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("FAIL release.json is missing", bad.stdout)


class WorkflowTests(unittest.TestCase):
    def test_release_build_offers_the_stable_scope(self):
        text = (ROOT / ".github" / "workflows" / "release-build.yml").read_text()
        self.assertIn("          - stable\n", text)

    def test_upload_workflow_checks_before_uploading_the_expected_artifact(self):
        text = (ROOT / ".github" / "workflows" / "release-qualification.yml").read_text()
        self.assertLess(text.index("check-qualification-bundle.py"), text.index("actions/upload-artifact"))
        self.assertIn("name: release-qualification\n", text)
        self.assertIn('"$EVIDENCE_FOLDER"', text)

    def test_upload_workflow_runs_on_push_to_an_evidence_branch(self):
        text = (ROOT / ".github" / "workflows" / "release-qualification.yml").read_text()
        self.assertIn("  push:\n    branches:\n      - 'qualification-evidence/**'\n", text)
        self.assertIn('folder="qualification/evidence/$tag"', text)
        # The folder name is checked before it is used, so a branch cannot point the upload elsewhere.
        self.assertLess(text.index("grep -Eq '^v[0-9]+"), text.index('folder="qualification/evidence/$tag"'))


if __name__ == "__main__":
    unittest.main()
