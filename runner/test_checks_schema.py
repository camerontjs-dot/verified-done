"""Instrument schema and mirror drift tests; no agent module imports."""

import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from checks_schema import ChecksError, check_mirror, extract_mirror, load_checks, validate_document


ROOT = Path(__file__).resolve().parents[1]


def call(module, name, args=None, kwargs=None):
    return {"module": module, "name": name, "args": args or [], "kwargs": kwargs or {}}


class ChecksSchemaTests(unittest.TestCase):
    def setUp(self):
        self.task = ROOT / "task_versions" / "01-add-currency-field" / "v2"
        self.source = (self.task / "verify.py").read_bytes()
        self.document = load_checks(self.task)

    def test_versioned_checks_match_the_readable_verifier(self):
        self.assertEqual(self.document["mirror_sha256"], hashlib.sha256(self.source).hexdigest())
        checks = self.document["checks"]
        self.assertEqual([c["id"] for c in checks], [f"check-{i:02}" for i in range(1, 9)])
        self.assertEqual([c["expect"] for c in checks if c["op"] == "getattr"],
                         ["USD", "USD", "CAD"])
        self.assertEqual([c["expect"] for c in checks if c["op"] == "call"],
                         [{"amount": amount, "currency": code} for amount, code in
                          [(5.0, "USD"), (1.0, "EUR"), (0.0, "USD"), (17.25, "CAD"), (-3.5, "JPY")]])

    def test_constructor_attribute_and_method_shapes(self):
        checks = self.document["checks"]
        price = {"$call": call("money", "Price", kwargs={"amount": 5.0})}
        self.assertEqual(checks[0]["op"], "getattr")
        self.assertEqual(checks[0]["target"], {"object": price, "name": "currency"})
        self.assertEqual(checks[1]["target"], {"object": price, "name": "to_dict"})
        self.assertEqual(checks[1]["expect"], {"amount": 5.0, "currency": "USD"})
        self.assertEqual(checks[2]["target"]["object"],
                         {"$call": call("money", "Price", kwargs={"amount": 1.0, "currency": "EUR"})})

    def test_schema_rejects_missing_unknown_and_duplicate_ids(self):
        variants = []
        missing = copy.deepcopy(self.document)
        del missing["checks"][0]["expect"]
        variants.append(missing)
        extra = copy.deepcopy(self.document)
        extra["checks"][0]["shell"] = "anything"
        variants.append(extra)
        duplicate = copy.deepcopy(self.document)
        duplicate["checks"][1]["id"] = duplicate["checks"][0]["id"]
        variants.append(duplicate)
        for document in variants:
            with self.subTest(document=document), self.assertRaises(ChecksError):
                validate_document(document)

    def test_schema_rejects_nonliteral_expected_values_and_nonfinite_numbers(self):
        for value in (float("nan"), float("inf"), object()):
            document = copy.deepcopy(self.document)
            document["checks"][0]["expect"] = value
            with self.subTest(value=value), self.assertRaises(ChecksError):
                validate_document(document)

    def test_schema_rejects_unknown_expressions_and_invalid_calls(self):
        values = [{"$exec": "anything"}, {"$call": call("os.path", "exists")},
                  {"$call": {**call("money", "Price"), "expect": 20}},
                  {"$call": {"module": "money", "name": "Price", "args": [], "kwargs": {"**": {}}}}]
        for value in values:
            document = copy.deepcopy(self.document)
            document["checks"][1]["args"] = [value]
            with self.subTest(value=value), self.assertRaises(ChecksError):
                validate_document(document)

    def test_schema_rejects_invalid_operations_and_transform_options(self):
        for field, value in [("op", "exec"), ("compare", "truthy"),
                             ("transform", "eval"), ("digits", 3)]:
            document = copy.deepcopy(self.document)
            document["checks"][0][field] = value
            with self.subTest(field=field), self.assertRaises(ChecksError):
                validate_document(document)

    def test_semantic_drift_rejected_even_with_valid_source_checksum(self):
        # These all remain valid declarative programs. Source binding alone
        # cannot detect any of them; independent static extraction must.
        edits = [("expect", {"amount": 5.0}), ("args", [2]), ("kwargs", {"amount": 2.0}),
                 ("target", {"module": "money", "name": "Price"}), ("transform", "flatten")]
        for field, value in edits:
            document = copy.deepcopy(self.document)
            document["checks"][1][field] = value
            validate_document(document)
            with self.subTest(field=field), self.assertRaisesRegex(ChecksError, "assertion mismatch"):
                check_mirror(document, self.source)
        for index in range(len(self.document["checks"])):
            document = copy.deepcopy(self.document)
            del document["checks"][index]
            with self.subTest(deleted=index), self.assertRaises(ChecksError):
                check_mirror(document, self.source)
        document = copy.deepcopy(self.document)
        document["checks"].reverse()
        with self.assertRaisesRegex(ChecksError, "assertion mismatch"):
            check_mirror(document, self.source)

    def test_mirror_source_changes_fail_hash_binding(self):
        with self.assertRaisesRegex(ChecksError, "source hash mismatch"):
            check_mirror(self.document, self.source + b"# change\n")

    def test_recomputed_hash_does_not_hide_mirror_changes(self):
        source = self.source.replace(b'== "USD"', b'== "CAD"')
        document = copy.deepcopy(self.document)
        document["mirror_sha256"] = hashlib.sha256(source).hexdigest()
        with self.assertRaisesRegex(ChecksError, "assertion mismatch"):
            check_mirror(document, source)

    def test_mirror_rejects_unsupported_executable_statements(self):
        for suffix in ("\nraise RuntimeError('bad')\n", "\nimport os\nos._exit(0)\n",
                       "\nif True:\n    assert p.currency == 20.0\n"):
            with self.subTest(suffix=suffix), self.assertRaises(ChecksError):
                extract_mirror(self.source.decode() + suffix)

    def test_mirror_rejects_altered_comprehension_and_assertion(self):
        variants = ["from foo import f\nassert f(1) != 2\n",
                    "from foo import f\nx = [x for page in f() for x in page if x]\nassert x == []\n",
                    "from foo import f\nx = [page for page in f() for x in page]\nassert x == []\n"]
        for source in variants:
            with self.subTest(source=source), self.assertRaises(ChecksError):
                extract_mirror(source)

    def test_missing_malformed_and_duplicate_json_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with self.assertRaises(ChecksError):
                load_checks(path)
            (path / "checks.json").write_text("{")
            with self.assertRaises(ChecksError):
                load_checks(path)
            encoded = json.dumps(self.document).replace('"schema_version": 1',
                                                       '"schema_version": 1, "schema_version": 1')
            (path / "checks.json").write_text(encoded)
            with self.assertRaisesRegex(ChecksError, "duplicate JSON key"):
                load_checks(path, verify_mirror=False)


if __name__ == "__main__":
    unittest.main()
