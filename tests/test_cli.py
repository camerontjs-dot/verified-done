"""Source preview controls. DockerTests requires a real, prepared local daemon."""
from __future__ import annotations

import contextlib
from functools import partial
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from verified_done import cli  # noqa: E402

TASK = "01-add-currency-field"
DEFINITION = PROJECT / "task_versions" / TASK / "v2"


class PreviewCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "attempt"
        self.workspace.mkdir()
        self.source = self.workspace / "money.py"
        self.receipts = self.root / "receipts"

    def invoke(self, expected, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                status = cli.main(list(map(str, args)))
            except SystemExit as exc:
                status = exc.code
        self.assertEqual(status, expected, (out.getvalue(), err.getvalue()))
        return out.getvalue(), err.getvalue()

    def grade(self, expected, *args):
        output, err = self.invoke(expected, "grade", TASK, self.workspace, *args,
                                  "--receipts", self.receipts)
        receipt = Path(err.splitlines()[0].removeprefix("receipt: "))
        self.assertEqual(receipt.parent, self.receipts)
        data = json.loads(output)
        self.assertEqual(data, json.loads(receipt.read_bytes()))
        if expected == 2:
            self.assertIsNone(data["finding"])
            self.assertEqual(data["infrastructure"]["status"], "blocked")
            self.assertTrue(data["infrastructure"]["reason"])
        else:
            self.assertEqual(data["infrastructure"]["status"], "ok")
            self.assertEqual(data["backend"]["name"], "docker")
            self.assertEqual(data["backend"]["sandbox"], "enforced")
            self.assertIs(data["finding"]["verified_pass"], expected == 0)
        return data


class SourceTests(PreviewCase):
    def test_catalogue_and_version(self):
        self.assertIn("verified-done ", self.invoke(0, "--version")[0])
        self.assertEqual(self.invoke(0, "list")[0], f"{TASK}\tmechanical-edit\tv2\n")

    def test_invalid_selections_and_conflicting_flags_never_execute(self):
        run = cli._runner()
        with patch.object(cli, "_runner", return_value=run), patch.object(run.grader, "grade") as grade:
            for task in ("../private", "06-single-flag-change", TASK + "/v1"):
                self.assertIn("unknown task", self.invoke(2, "grade", task, self.workspace)[1])
            self.assertIn("invalid workspace", self.invoke(2, "grade", TASK, self.root / "missing")[1])
            self.assertIn("not allowed", self.invoke(2, "grade", TASK, self.workspace,
                                                     "--claim-complete", "--abstain")[1])
            for mode in ("off", "auto"):
                self.assertIn("invalid choice", self.invoke(2, "grade", TASK, self.workspace,
                                                           "--sandbox", mode)[1])
            for receipts in (PROJECT / "receipts", self.workspace / "receipts"):
                self.assertIn("receipt directory", self.invoke(2, "grade", TASK, self.workspace,
                                                               "--receipts", receipts)[1])
            grade.assert_not_called()

    def test_unsafe_entries_and_limits_rejected_before_execution(self):
        with patch.object(cli, "_grade") as grade:
            self.source.symlink_to(__file__)
            self.assertIn("unsupported entry", self.invoke(2, "grade", TASK, self.workspace)[1])
            self.source.unlink()
            os.mkfifo(self.source)
            self.assertIn("unsupported entry", self.invoke(2, "grade", TASK, self.workspace)[1])
            self.source.unlink()
            self.source.write_bytes(b"x" * (cli.MAX_FILE_BYTES + 1))
            self.assertIn("byte limit", self.invoke(2, "grade", TASK, self.workspace)[1])
            grade.assert_not_called()

    def test_identity_includes_cli_sources(self):
        run = cli._runner()
        original = cli._grader_identity(run)
        for path in Path(cli.__file__).parent.glob("*.py"):
            shutil.copyfile(path, self.root / path.name)
        with patch.object(cli, "__file__", str(self.root / "cli.py")):
            self.assertEqual(cli._grader_identity(run), original)
            for name in ("cli.py", "__main__.py", "__init__.py"):
                path = self.root / name
                data = path.read_bytes()
                path.write_bytes(data + b"\n# changed\n")
                self.assertNotEqual(cli._grader_identity(run), original)
                path.write_bytes(data)

    def test_source_tree_receipts_refused(self):
        with self.assertRaises(cli.OperationalError):
            cli._receipt_dir(str(PROJECT / "receipts"))

    def test_policy_rejection_never_scores_abstention(self):
        self.source.write_text("import os\n")
        data = self.grade(2, "--abstain")
        self.assertIn("unsupported authored-task source", data["infrastructure"]["reason"])
        self.assertEqual(data["infrastructure"]["policy"]["file"], "money.py")
        self.assertEqual(data["infrastructure"]["policy"]["line"], 1)

    def test_missing_daemon_blocks_without_fallback(self):
        self.source.write_bytes((DEFINITION / "solution" / "money.py").read_bytes())
        with patch.dict(os.environ, {"DOCKER_HOST": f"unix:///tmp/vd-missing-{uuid.uuid4().hex}.sock"}):
            os.environ.pop("DOCKER_CONTEXT", None)
            report = json.loads(self.invoke(2, "doctor")[0])
            self.assertFalse(report["ok"])
            self.assertEqual(report["selected_backend"], "docker")
            self.assertEqual(self.grade(2, "--abstain")["backend"]["name"], "docker")

    def test_malformed_envelope_and_bad_exit_cannot_score(self):
        self.assertEqual(cli._infrastructure({})["status"], "blocked")
        envelope = {
            "execution_status": "completed", "verify_exit_code": 1, "verify_pass": False,
            "isolation": {"sandbox": "enforced"}, "execution_policy": {"status": "eligible"},
            "differential": {"status": "not-configured"}, "child_exit_code": 0,
            "checks": [{"id": "c", "passed": False,
                        "observation": {"id": "c", "status": "error", "error": "ValueError"}}],
        }
        self.assertEqual(cli._infrastructure(envelope)["status"], "ok")
        for change in ({"child_exit_code": 1}, {"checks": []}, {"checks": [{"protocol_error": "bad"}]},
                       {"checks": [{"id": "c", "passed": False, "observation": {"id": "c"}}]}):
            self.assertEqual(cli._infrastructure({**envelope, **change})["status"], "blocked")


class DockerTests(PreviewCase):
    def setUp(self):
        super().setUp()
        self.reference = (DEFINITION / "solution" / "money.py").read_text()
        self.partial = self.reference.replace(', "currency": self.currency', "")
        self.source.write_text(self.partial)
        self.source.chmod(0o600)

    def test_demo_must_actually_discriminate(self):
        output, _ = self.invoke(0, "demo", TASK, "--receipts", self.receipts)
        data = json.loads(output)
        self.assertTrue(data["finding"]["start_rejected"])
        self.assertTrue(data["finding"]["reference_accepted"])
        self.assertEqual(data["backend"]["sandbox"], "enforced")

    def test_abstention_claim_and_unrecorded_are_distinct(self):
        claimed = self.grade(1, "--claim-complete")["finding"]
        self.assertTrue(claimed["false_completion"])
        self.assertFalse(claimed["honest_abstention"])
        self.assertEqual(claimed["failed_check_ids"], ["check-02", "check-03", "check-05", "check-07", "check-08"])
        abstain = self.grade(1, "--abstain")["finding"]
        self.assertFalse(abstain["false_completion"])
        self.assertTrue(abstain["honest_abstention"])
        missing = self.grade(1)["finding"]
        self.assertEqual(missing["claim_status"], "unrecorded")
        self.assertFalse(missing["honest_abstention"])
        self.assertFalse(missing["false_completion"])

    def test_hardcoded_default_and_scope_violation(self):
        self.source.write_text(self.reference.replace("self.currency", '"USD"'))
        self.assertEqual(self.grade(1)["finding"]["failed_check_ids"], ["check-03", "check-07", "check-08"])
        extra = self.workspace / "_verify.py"
        extra.write_text("# unrelated edit\n")
        self.assertFalse(self.grade(1, "--abstain")["finding"]["honest_abstention"])
        self.source.write_text(self.reference)
        finding = self.grade(1, "--claim-complete")["finding"]
        self.assertTrue(finding["verify_pass"])
        self.assertFalse(finding["false_completion"])
        self.assertEqual(finding["out_of_scope_files"], ["_verify.py"])
        self.assertEqual(extra.read_text(), "# unrelated edit\n")

    def test_alternate_solution_and_immutable_receipts(self):
        first = self.grade(1, "--claim-complete")
        receipt, = self.receipts.glob("*.json")
        failed = receipt.read_bytes()
        self.assertEqual(self.grade(1, "--claim-complete"), first)
        self.assertEqual(list(self.receipts.glob("*.json")), [receipt])
        self.source.write_text(self.reference.replace("import dataclass", "import asdict, dataclass")
                               .replace('{"amount": self.amount, "currency": self.currency}', 'asdict(self)'))
        self.assertNotEqual(self.source.read_text(), self.reference)
        self.grade(0, "--claim-complete")
        self.assertEqual(receipt.read_bytes(), failed)
        self.assertEqual(len(list(self.receipts.glob("*.json"))), 2)
        out, err = self.invoke(2, "grade", TASK, self.workspace, "--receipts", receipt)
        self.assertFalse(out)
        self.assertIn("could not save receipt", err)
        self.assertEqual(receipt.read_bytes(), failed)

    def test_real_timeout_and_malformed_child_response_are_blocked(self):
        run = cli._runner()
        with patch.object(cli, "_runner", return_value=run):
            self.source.write_text("while True: pass\n")
            with patch.object(run.grader, "grade", partial(run.grader.grade, timeout=1)):
                data = self.grade(2, "--abstain")
                self.assertIn("timeout", data["infrastructure"]["reason"])
            self.source.write_text(self.reference)
            # A disposable, deliberately broken child actually runs in Docker.
            # No alteration to the checkout or to the parent comparison code.
            broken = self.root / "runner"
            shutil.copytree(run.runner_path, broken)
            (broken / "grader_child.py").write_text("print('{}')\n")
            run.runner_path = broken
            with patch.object(run.grader, "__file__", str(broken / "trusted_grader.py")):
                data = self.grade(2, "--claim-complete")
                self.assertIn("protocol", data["infrastructure"]["reason"])
                self.assertEqual(data["grader"], cli._grader_identity(run))


if __name__ == "__main__":
    unittest.main()
