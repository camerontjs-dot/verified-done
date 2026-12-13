"""Bounded declarative-check schema and static readable-mirror validation.

This is trusted parent-side source. It parses mirrors without executing them.
The supported AST subset is deliberately limited to authored tasks;
unsupported mirror constructs fail closed instead of being silently omitted.
Checks and mirrors are public instrument definitions, not agent input. Editing
either requires review and, for changed semantics, a new task version.
"""

import ast
import copy
import hashlib
import json
import math
import re
from pathlib import Path


class ChecksError(ValueError):
    """Malformed instrument or a declarative/mirror disagreement."""


def _require(condition, message):
    if not condition:
        raise ChecksError(message)


def _keys(value, required, optional=()):
    _require(type(value) is dict, "expected object")
    _require(set(required) <= value.keys(), "missing required field")
    _require(value.keys() <= set(required) | set(optional), "unknown field")


def _identifier(value):
    _require(type(value) is str and value.isidentifier() and not value.startswith("__"),
             "invalid identifier")


def _literal(value):
    if value is None or type(value) in (bool, str, int):
        return
    if type(value) is float:
        _require(math.isfinite(value), "non-finite literal")
        return
    if type(value) is list:
        for item in value:
            _literal(item)
        return
    if type(value) is dict:
        for key, item in value.items():
            _require(type(key) is str, "non-string object key")
            _literal(item)
        return
    raise ChecksError("non-JSON literal")


def _target(value):
    _require(type(value) is dict, "invalid target")
    if "module" in value:
        _keys(value, {"module", "name"})
        _identifier(value["module"])
    else:
        _keys(value, {"object", "name"})
        _expression(value["object"])
        _require(type(value["object"]) is dict and
                 ("$call" in value["object"] or "$getattr" in value["object"]),
                 "object target must be an expression")
    _identifier(value["name"])


def _call(value):
    _require(type(value) is dict, "invalid call expression")
    target = {key: value[key] for key in ("module", "object", "name") if key in value}
    _target(target)
    _keys(value, set(target) | {"args", "kwargs"})
    _require(type(value["args"]) is list and type(value["kwargs"]) is dict,
             "invalid arguments")
    for arg in value["args"]:
        _expression(arg)
    for key, arg in value["kwargs"].items():
        _identifier(key)
        _expression(arg)


def _expression(value):
    if type(value) is dict and "$call" in value:
        _keys(value, {"$call"})
        _call(value["$call"])
    elif type(value) is dict and "$getattr" in value:
        _keys(value, {"$getattr"})
        _target(value["$getattr"])
    elif type(value) is list:
        for item in value:
            _expression(item)
    elif type(value) is dict:
        for key, item in value.items():
            _require(type(key) is str and not key.startswith("$"), "reserved expression key")
            _expression(item)
    else:
        _literal(value)


def validate_document(document):
    """Validate schema version 1. Returns None; malformed checks raise ChecksError."""
    _keys(document, {"schema_version", "mirror_sha256", "checks"})
    _require(type(document["schema_version"]) is int and document["schema_version"] == 1,
             "unsupported schema version")
    _require(type(document["mirror_sha256"]) is str and
             re.fullmatch(r"[0-9a-f]{64}", document["mirror_sha256"]), "invalid mirror hash")
    _require(type(document["checks"]) is list and document["checks"], "checks must be nonempty")
    ids = set()
    for check in document["checks"]:
        _keys(check, {"id", "op", "target", "args", "kwargs", "expect", "compare"},
              {"digits", "transform"})
        _require(type(check["id"]) is str and check["id"] and check["id"] not in ids,
                 "invalid or duplicate check id")
        ids.add(check["id"])
        _require(check["op"] in ("call", "getattr", "script"), "unsupported operation")
        _target(check["target"])
        _call({**check["target"], "args": check["args"], "kwargs": check["kwargs"]})
        if check["op"] == "getattr":
            _require(check["args"] == [] and check["kwargs"] == {}, "getattr takes no arguments")
        if check["op"] == "script":
            _require(set(check["target"]) == {"module", "name"} and check["target"]["name"] == "script"
                     and check["args"] == [] and check["kwargs"] == {} and check["expect"] is None
                     and check["compare"] == "equal", "invalid workspace script check")
        _literal(check["expect"])
        _require(check["compare"] in ("equal", "round"), "unsupported comparison")
        if check["compare"] == "round":
            _require(type(check.get("digits")) is int and check["digits"] == 2,
                     "only round(..., 2) is supported")
        else:
            _require("digits" not in check, "digits requires round comparison")
        _require("transform" not in check or check["transform"] == "flatten",
                 "unsupported transformation")


class _Mirror:
    def __init__(self):
        self.exports = {}
        self.modules = set()
        self.values = {}
        self.checks = []

    def target(self, node):
        if isinstance(node, ast.Name) and node.id in self.exports:
            return copy.deepcopy(self.exports[node.id])
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in self.modules:
                return {"module": node.value.id, "name": node.attr}
            return {"object": self.expression(node.value), "name": node.attr}
        raise ChecksError("unsupported mirror target")

    def expression(self, node):
        if isinstance(node, ast.Name) and node.id in self.values:
            return copy.deepcopy(self.values[node.id])
        if isinstance(node, ast.Call):
            # Trusted constant expansion, never eval/compile/exec the mirror.
            if isinstance(node.func, ast.Name) and node.func.id == "list":
                _require(not node.keywords and len(node.args) == 1, "unsupported list expansion")
                inner = node.args[0]
                _require(isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name) and
                         inner.func.id == "range" and len(inner.args) == 1 and not inner.keywords,
                         "unsupported range expansion")
                size = ast.literal_eval(inner.args[0])
                _require(type(size) is int and 0 <= size <= 10000, "invalid constant range")
                return list(range(size))
            _require(all(keyword.arg is not None for keyword in node.keywords),
                     "unsupported expanded arguments")
            _require(len({keyword.arg for keyword in node.keywords}) == len(node.keywords),
                     "duplicate keyword argument")
            return {"$call": {**self.target(node.func),
                              "args": [self.expression(arg) for arg in node.args],
                              "kwargs": {kw.arg: self.expression(kw.value) for kw in node.keywords}}}
        if isinstance(node, ast.Attribute):
            return {"$getattr": self.target(node)}
        if isinstance(node, ast.List):
            return [self.expression(item) for item in node.elts]
        if isinstance(node, ast.Dict):
            _require(all(key is not None for key in node.keys), "unsupported dictionary expansion")
            keys = [ast.literal_eval(key) for key in node.keys]
            _require(len(set(keys)) == len(keys), "duplicate dictionary key")
            return {key: self.expression(value) for key, value in zip(keys, node.values)}
        try:
            value = ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError) as exc:
            raise ChecksError("unsupported mirror expression") from exc
        _literal(value)
        return value

    def observed(self, node):
        if isinstance(node, ast.Name) and node.id in self.values:
            value = copy.deepcopy(self.values[node.id])
            if type(value) is dict and "$flatten" in value:
                return value["$flatten"], {"transform": "flatten"}
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "round"):
            _require(len(node.args) == 2 and not node.keywords and
                     ast.literal_eval(node.args[1]) == 2, "unsupported round shape")
            return self.expression(node.args[0]), {"compare": "round", "digits": 2}
        return self.expression(node), {}

    def flatten(self, node):
        # Exactly [x for page in <call> for x in page], including binding names.
        _require(len(node.generators) == 2, "unsupported comprehension")
        outer, inner = node.generators
        _require(isinstance(outer.target, ast.Name) and isinstance(inner.target, ast.Name)
                 and not outer.ifs and not inner.ifs and not outer.is_async and not inner.is_async
                 and isinstance(inner.iter, ast.Name) and inner.iter.id == outer.target.id
                 and isinstance(node.elt, ast.Name) and node.elt.id == inner.target.id,
                 "unsupported flatten comprehension")
        return {"$flatten": self.expression(outer.iter)}

    def statement(self, node):
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and
            isinstance(node.value.func, ast.Name) and node.value.func.id in self.exports and
            self.exports[node.value.func.id] == {"module": "runpy", "name": "run_path"}):
            call = node.value
            _require(len(call.args) == 1 and len(call.keywords) == 1 and call.keywords[0].arg == "run_name"
                     and ast.literal_eval(call.keywords[0].value) == "__main__", "unsupported script mirror")
            filename = ast.literal_eval(call.args[0])
            _require(type(filename) is str and filename.endswith(".py") and "/" not in filename and "\\" not in filename,
                     "workspace script must be a basename")
            _identifier(filename[:-3])
            self.checks.append({"id": f"check-{len(self.checks) + 1:02}", "op": "script",
                                "target": {"module": filename[:-3], "name": "script"}, "args": [], "kwargs": {},
                                "expect": None, "compare": "equal"})
            return
        if isinstance(node, ast.ImportFrom):
            _require(node.level == 0 and node.module is not None, "relative import unsupported")
            _identifier(node.module)
            for alias in node.names:
                _require(alias.asname is None and alias.name not in self.exports, "unsupported import alias")
                _identifier(alias.name)
                self.exports[alias.name] = {"module": node.module, "name": alias.name}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                _require(alias.asname is None, "unsupported module alias")
                _identifier(alias.name)
                self.modules.add(alias.name)
        elif isinstance(node, ast.Assign):
            _require(len(node.targets) == 1 and isinstance(node.targets[0], ast.Name),
                     "unsupported assignment")
            self.values[node.targets[0].id] = (self.flatten(node.value) if
                                             isinstance(node.value, ast.ListComp) else self.expression(node.value))
        elif isinstance(node, ast.Assert):
            test = node.test
            _require(isinstance(test, ast.Compare) and len(test.ops) == 1 and
                     isinstance(test.ops[0], ast.Eq), "unsupported assertion")
            observed, extra = self.observed(test.left)
            _require(type(observed) is dict and len(observed) == 1 and
                     next(iter(observed)) in ("$call", "$getattr"), "unsupported observation")
            op = "call" if "$call" in observed else "getattr"
            target = observed["$" + op]
            check = {"id": f"check-{len(self.checks) + 1:02}", "op": op,
                     "target": {key: value for key, value in target.items() if key not in ("args", "kwargs")},
                     "args": target.get("args", []), "kwargs": target.get("kwargs", {}),
                     "expect": self.expression(test.comparators[0]), "compare": "equal", **extra}
            _literal(check["expect"])
            # Assertion diagnostics cannot change a passing observation. Restrict
            # their grammar too so unrelated executable code is never ignored.
            if node.msg is not None:
                self.expression(node.msg)
            self.checks.append(check)
        elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and
              isinstance(node.value.func, ast.Name) and node.value.func.id == "print" and
              not node.value.keywords and len(node.value.args) == 1 and
              isinstance(node.value.args[0], ast.Constant) and node.value.args[0].value == "ok"):
            pass
        else:
            raise ChecksError(f"unsupported mirror statement: {type(node).__name__}")


def extract_mirror(source):
    """Extract supported mirror assertions statically, in their original order."""
    try:
        tree = ast.parse(source)
        mirror = _Mirror()
        for statement in tree.body:
            mirror.statement(statement)
        return mirror.checks
    except (SyntaxError, ValueError, TypeError) as exc:
        if isinstance(exc, ChecksError):
            raise
        raise ChecksError("invalid mirror") from exc


def check_mirror(document, source):
    """Require both exact source binding and actual assertion-level agreement."""
    validate_document(document)
    _require(hashlib.sha256(source).hexdigest() == document["mirror_sha256"], "mirror source hash mismatch")
    extracted = extract_mirror(source.decode("utf-8"))
    actual = [{key: value for key, value in check.items() if key != "id"}
              for check in document["checks"]]
    expected = [{key: value for key, value in check.items() if key != "id"} for check in extracted]
    # Canonical serialization preserves e.g. bool/int and int/float distinctions
    # which Python's structural == alone would accept.
    _require(json.dumps(actual, sort_keys=True, allow_nan=False) ==
             json.dumps(expected, sort_keys=True, allow_nan=False), "mirror assertion mismatch")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def load_checks(task_dir, *, verify_mirror=True):
    """Load a task's checks; by default validate against its verify.py mirror."""
    task_dir = Path(task_dir)
    try:
        document = json.loads((task_dir / "checks.json").read_text(encoding="utf-8"),
                              object_pairs_hook=_unique_object)
        validate_document(document)
        if verify_mirror:
            check_mirror(document, (task_dir / "verify.py").read_bytes())
        return document
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ChecksError(f"cannot load task checks: {exc}") from exc
