"""Receipts made from finished test results must pass the release gate's own checks."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import time
import unittest

from tests import test_soak as soak_tests  # helpers only; its test classes are not re-run from here

ROOT = Path(__file__).resolve().parents[1]


def load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


receipts = load_script("make_qualification_receipts", "make-qualification-receipts.py")
gate = load_script("release_candidate_gate", "release-candidate-gate.py")
COMMIT = "c" * 40
ARTIFACTS = {"rackmarshal-1.3.0-py3-none-any.whl": "1" * 64, "rackmarshal-1.3.0.tar.gz": "2" * 64,
             "rackmarshal-installer-1.3.0.tar.gz": "3" * 64, "rackmarshal-investigator-1.3.0-local.zip": "4" * 64}


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.out = self.dir / "evidence"
        self.sums = self.dir / "dist.sha256"
        self.sums.write_text("".join("%s  dist/%s\n" % (h, n) for n, h in sorted(ARTIFACTS.items())))

    def soak(self, hours, finish=True, minimum=2, routine=None, same_observation=False, glitch_last=False):
        """A real soak folder made by the soak driver, with one 'hour' shrunk to 10 ms."""
        helper = soak_tests.DriverTests("test_samples_chain_and_validate")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        helper.scaled_hours(0.01, {24: minimum, 72: minimum})
        helper.config["package_version"] = "1.3.0"
        helper.config["hostname"] = "private-host-name"
        if routine:
            helper.config["routine_domains"] = routine
        helper.use_window(hours)
        helper.take(same_observation=same_observation)
        if finish:
            time.sleep(hours * 0.01 + 0.05)
            helper.take(same_observation=same_observation, fail_first=1 if glitch_last else 0)
        return helper.work

    def run_tool(self, *argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = receipts.main(list(argv))
        return code, buffer.getvalue()

    def test_a_72_hour_soak_becomes_a_synthetic_window_receipt(self):
        work = self.soak(72)
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertEqual(code, 0, text)
        receipt = json.loads((self.out / "synthetic_72h.json").read_text())
        self.assertEqual((receipt["kind"], receipt["source_commit"], receipt["artifacts"], len(receipt["samples"])),
                         ("disposable_synthetic", COMMIT, ARTIFACTS, 2))
        self.assertNotIn("private-host-name", json.dumps(receipt))
        # The gate's own window check (its 72-hour minimum shrunk to match the shrunk soak).
        gate.verify_window(receipt, "disposable_synthetic", min_hours=0.0001)

    def test_window_length_must_match_the_gate(self):
        work = self.soak(24)
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("needs a 72-hour soak; this one was 24 hours", text)
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "installer_soak_24h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads((self.out / "installer_soak_24h.json").read_text())["kind"], "installer_soak")

    def test_unfinished_stopped_or_edited_soaks_are_refused(self):
        work = self.soak(72, finish=False)
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertIn("has not finished", text)
        work = self.soak(72)
        receipt = work / "receipts" / "00000001.json"
        receipt.chmod(0o600)
        receipt.write_text(receipt.read_text().replace('"PASS"', '"PASS" ', 1))
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("receipt chain does not check out", text)
        (work / "STOP.json").write_text("{}")
        code, text = self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertIn("the soak stopped", text)

    def window(self, work, gate_name):
        return self.run_tool("window", "--soak", str(work), "--gate", gate_name,
                             "--artifacts", str(self.sums), "--out", str(self.out))

    def test_a_routine_use_soak_becomes_the_production_receipt(self):
        work = self.soak(72, routine=["PVE", "ZFS"])
        code, text = self.window(work, "production_routine_72h")
        self.assertEqual(code, 0, text)
        receipt = json.loads((self.out / "production_routine_72h.json").read_text())
        self.assertEqual(receipt["kind"], "production_routine_use")
        self.assertEqual(receipt["domains"], {"PVE": {"distinct_observations": 2}, "ZFS": {"distinct_observations": 2}})
        self.assertEqual(receipt["scope"], "routine use of real systems; domains: PVE, ZFS")
        gate.verify_window(receipt, "production_routine_use", min_hours=0.0001)

    def test_a_retried_sample_is_listed_in_the_receipt(self):
        original = receipts.driver.RETRY_WAIT_SECONDS
        receipts.driver.RETRY_WAIT_SECONDS = 0
        self.addCleanup(setattr, receipts.driver, "RETRY_WAIT_SECONDS", original)
        code, text = self.window(self.soak(72, routine=["PVE"], glitch_last=True), "production_routine_72h")
        self.assertEqual(code, 0, text)
        receipt = json.loads((self.out / "production_routine_72h.json").read_text())
        self.assertEqual((receipt["retried_samples"], receipt["retried_sample_sequences"]), (1, [1]))

    def test_soak_kind_must_match_the_gate(self):
        code, text = self.window(self.soak(72), "production_routine_72h")
        self.assertIn("needs a routine-use soak", text)
        code, text = self.window(self.soak(72, routine=["PVE"]), "synthetic_72h")
        self.assertIn("needs a synthetic soak; this one watched real systems (PVE)", text)

    def test_a_domain_that_never_collected_again_is_refused(self):
        code, text = self.window(self.soak(72, routine=["ZFS"], same_observation=True), "production_routine_72h")
        self.assertEqual(code, 2)
        self.assertIn("domain ZFS showed the same observation in every sample", text)

    def test_simple_receipts_need_a_note_and_a_known_gate(self):
        base = ["--source-commit", COMMIT, "--artifacts", str(self.sums), "--out", str(self.out)]
        self.assertEqual(self.run_tool("gate", "--gate", "tests", "--note", "CI run 1 passed", *base)[0], 0)
        self.assertIn("--note", self.run_tool("gate", "--gate", "lifecycle", "--note", "  ", *base)[1])
        self.assertIn("gate must be one of", self.run_tool("gate", "--gate", "vibes", "--note", "x", *base)[1])
        self.assertIn("already exists", self.run_tool("gate", "--gate", "tests", "--note", "again", *base)[1])
        self.run_tool("gate", "--gate", "activation_local_explicit", "--note", "asked one question", *base)
        receipt = json.loads((self.out / "activation_local_explicit.json").read_text())
        self.assertEqual(receipt["activation"], "local_explicit")

    def test_artifact_list_must_be_sha256sum_output(self):
        self.sums.write_text("not a checksum line\n")
        code, text = self.run_tool("gate", "--gate", "tests", "--source-commit", COMMIT, "--note", "x",
                                   "--artifacts", str(self.sums), "--out", str(self.out))
        self.assertEqual(code, 2)
        self.assertIn("not a sha256sum line", text)

    def test_full_record_passes_the_release_gate(self):
        work = self.soak(72)
        common = ["--artifacts", str(self.sums), "--out", str(self.out)]
        self.run_tool("window", "--soak", str(work), "--gate", "synthetic_72h", *common)
        for name in ("tests", "lifecycle", "privacy_review", "dependency_review",
                     "activation_local_explicit", "activation_private_hosted_explicit"):
            code, text = self.run_tool("gate", "--gate", name, "--source-commit", COMMIT, "--note", "checked", *common)
            self.assertEqual(code, 0, text)
        code, text = self.run_tool("record", "--source-commit", COMMIT, "--activation", "local_explicit",
                                   "--activation", "private_hosted_explicit", "--pending", "production_routine_72h",
                                   *common)
        self.assertEqual(code, 0, text)
        record = json.loads((self.out / "release.json").read_text())
        self.assertEqual(record["gates"]["production_routine_72h"], {"status": "PENDING"})
        original = gate.verify_window
        gate.verify_window = lambda r, kind, min_hours=72, min_samples=2: original(r, kind, 0.0001, min_samples)
        self.addCleanup(setattr, gate, "verify_window", original)
        self.assertTrue(gate.verify(record, self.out, COMMIT, ARTIFACTS, "candidate"))
        with self.assertRaisesRegex(ValueError, "gate not passed: production_routine_72h"):
            gate.verify(record, self.out, COMMIT, ARTIFACTS, "stable")

    def test_full_stable_record_passes_the_release_gate(self):
        common = ["--artifacts", str(self.sums), "--out", str(self.out)]
        self.run_tool("window", "--soak", str(self.soak(72)), "--gate", "synthetic_72h", *common)
        self.run_tool("window", "--soak", str(self.soak(72, routine=["HA"])), "--gate", "production_routine_72h", *common)
        for name in ("tests", "lifecycle", "privacy_review", "dependency_review",
                     "activation_local_explicit", "activation_private_hosted_explicit"):
            self.run_tool("gate", "--gate", name, "--source-commit", COMMIT, "--note", "checked", *common)
        code, text = self.run_tool("record", "--source-commit", COMMIT, "--activation", "local_explicit",
                                   "--activation", "private_hosted_explicit", *common)
        self.assertEqual(code, 0, text)
        original = gate.verify_window
        gate.verify_window = lambda r, kind, min_hours=72, min_samples=2: original(r, kind, 0.0001, min_samples)
        self.addCleanup(setattr, gate, "verify_window", original)
        record = json.loads((self.out / "release.json").read_text())
        self.assertTrue(gate.verify(record, self.out, COMMIT, ARTIFACTS, "stable"))

    def test_record_refuses_receipts_for_another_build(self):
        common = ["--artifacts", str(self.sums), "--out", str(self.out)]
        self.run_tool("gate", "--gate", "tests", "--source-commit", "d" * 40, "--note", "x", *common)
        code, text = self.run_tool("record", "--source-commit", COMMIT, *common)
        self.assertEqual(code, 2)
        self.assertIn("tests.json is for another commit", text)


if __name__ == "__main__":
    unittest.main()
