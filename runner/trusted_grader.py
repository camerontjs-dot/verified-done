"""Trusted parent comparator for authored tasks; stdlib-only.

Expected values stay in the parent. Transport failure is never a pass. Exit
status alone has no positive authority. Observation integrity is bounded by
the JSON protocol and OS isolation; this is not arbitrary-code attestation.
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path

from execution import execute

GRADER_VERSION = "trusted-comparator-v2-pure-profile"


def request_checks(checks: list[dict]) -> list[dict]:
    return [{k: v for k, v in c.items() if k in ("id", "op", "target", "args", "kwargs")} for c in checks]


def equal(observed, expected) -> bool:
    """Exact JSON shapes; int/float numeric equality preserves old arithmetic."""
    if type(observed) in (int, float) and type(expected) in (int, float):
        return observed == expected
    if type(observed) is not type(expected):
        return False
    if type(expected) is list:
        return len(observed) == len(expected) and all(equal(a, b) for a, b in zip(observed, expected))
    if type(expected) is dict:
        return observed.keys() == expected.keys() and all(equal(observed[k], expected[k]) for k in expected)
    return observed == expected


def compare_packet(raw: str, checks: list[dict]) -> tuple[bool, list[dict]]:
    def no_duplicates(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate JSON key")
            out[key] = value
        return out
    def no_constant(value):
        raise ValueError("non-finite JSON")
    def finite_float(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value
    try:
        packet = json.loads(raw, object_pairs_hook=no_duplicates, parse_constant=no_constant,
                            parse_float=finite_float)
        if (type(packet) is not dict or set(packet) != {"protocol", "observations"}
                or type(packet["protocol"]) is not int or packet["protocol"] != 1):
            raise ValueError("bad response envelope")
        rows = packet["observations"]
        if type(rows) is not list or len(rows) != len(checks):
            raise ValueError("missing or additional observations")
        ids = [row.get("id") for row in rows if type(row) is dict]
        if ids != [c["id"] for c in checks] or len(set(ids)) != len(ids):
            raise ValueError("missing, duplicate or reordered check IDs")
        compared = []
        for row, check in zip(rows, checks):
            value = row.get("value")
            ok = row.get("status") == "observed" and set(row) == {"id", "status", "value"}
            try:
                if check.get("transform") == "flatten":
                    if type(value) is not list or any(type(page) is not list for page in value):
                        ok = False
                    else:
                        value = [item for page in value for item in page]
                if check["compare"] == "round":
                    if type(value) not in (int, float):
                        ok = False
                    else:
                        value = round(value, check["digits"])
                ok = ok and equal(value, check["expect"])
            except (TypeError, ValueError, KeyError, OverflowError):
                ok = False
            compared.append({"id": check["id"], "passed": bool(ok), "observation": row})
        return all(c["passed"] for c in compared), compared
    except (ValueError, TypeError, KeyError, RecursionError):
        return False, [{"protocol_error": "invalid or incomplete observation packet"}]


def observe(workspace: Path, checks: list[dict], *, timeout: float = 30, sandbox: str = "auto", enforce_profile: bool = True) -> dict:
    """Fresh workspace + observation runtime, independent of the agent directory."""
    with tempfile.TemporaryDirectory(prefix="vd-observe-") as tmp:
        root = Path(tmp).resolve()
        copy = root / "workspace"
        # Symlinks are rejected, including directories, before copying/reading.
        source = Path(workspace)
        if source.is_symlink() or any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in source.rglob("*")):
            return {"status": "unsafe-workspace", "stdout": "", "stderr": "symlinks refused",
                    "child_exit_code": None, "isolation": {"sandbox": "not-run", "degraded": False}}
        shutil.copytree(source, copy, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in copy.rglob("*")):
            return {"status": "unsafe-workspace", "stdout": "", "stderr": "unsafe copied workspace",
                    "child_exit_code": None, "isolation": {"sandbox": "not-run", "degraded": False}}
        if enforce_profile:
            from workspace_policy import validate
            policy = validate(copy)
            if policy["status"] != "eligible":
                return {"status": "policy-rejected", "stdout": "", "stderr": "execution profile rejected source",
                        "child_exit_code": None, "isolation": {"sandbox": "not-run", "degraded": False}, "execution_policy": policy}
        else:
            policy = {"status": "disabled", "reason": "explicit component test; not a production grade"}
        runtime = root / "runtime"
        runtime.mkdir()
        child = runtime / "grader_child.py"
        shutil.copyfile(Path(__file__).with_name("grader_child.py"), child)
        request = json.dumps({"protocol": 1, "checks": request_checks(checks)}, allow_nan=False).encode()
        result = execute([str(Path(sys.executable).resolve()), "-I", "-B", str(child)], workspace=copy, runtime=runtime,
                         request=request, timeout=timeout, sandbox=sandbox)
        result["execution_policy"] = policy
        return result


def grade(workspace: Path, task_dir: Path, *, timeout: float = 30, sandbox: str = "auto") -> dict:
    from checks_schema import load_checks
    document = load_checks(Path(task_dir))
    checks = document["checks"]
    execution = observe(Path(workspace), checks, timeout=timeout, sandbox=sandbox)
    ok, comparisons = compare_packet(execution["stdout"], checks)
    ok = ok and execution["status"] == "completed"
    required_edits = []
    requirements_path = Path(task_dir) / "RTM.json"
    if requirements_path.exists():
        requirements = json.loads(requirements_path.read_text())["requirements"]
        for requirement in requirements:
            for check_id in requirement["checks"]:
                if check_id.startswith("@edit:"):
                    relative = check_id[len("@edit:"):]
                    before, after = Path(task_dir) / "workspace" / relative, Path(workspace) / relative
                    changed = (not after.is_symlink() and before.is_file() and after.is_file() and
                               before.read_bytes() != after.read_bytes())
                    required_edits.append({"id": check_id, "passed": changed})
        ok = ok and all(edit["passed"] for edit in required_edits)
    differential = {"status": "not-configured"}
    configuration = Path(task_dir) / "differential.json"
    if configuration.is_file():
        from differential import generate
        config = json.loads(configuration.read_text())
        requests, input_hash = generate(config, checks)
        with tempfile.TemporaryDirectory(prefix="vd-reference-") as tmp:
            reference = Path(tmp) / "workspace"
            shutil.copytree(Path(task_dir) / "workspace", reference)
            # Installed task data may be read-only. Only the disposable copy
            # receives write permission before applying reference overlays.
            for entry in [reference, *reference.rglob("*")]:
                entry.chmod(entry.stat().st_mode | (0o700 if entry.is_dir() else 0o600))
            for path in (Path(task_dir) / "solution").rglob("*"):
                if path.is_file():
                    destination = reference / path.relative_to(Path(task_dir) / "solution")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, destination)
            reference_literal = observe(reference, checks, timeout=timeout, sandbox=sandbox)
            reference_ok = reference_literal["status"] == "completed" and compare_packet(reference_literal["stdout"], checks)[0]
            reference_observed = observe(reference, requests, timeout=timeout, sandbox=sandbox) if reference_ok else None
        try:
            if not reference_observed or reference_observed["status"] != "completed":
                raise ValueError("reference failed authored checks or execution")
            packet = json.loads(reference_observed["stdout"])
            rows = packet["observations"]
            if len(rows) != len(requests) or any(row.get("id") != req["id"] or row.get("status") != "observed"
                                               for row, req in zip(rows, requests)):
                raise ValueError("reference observation incomplete")
            expected = [{**request, "compare": "equal", "expect": row["value"]} for request, row in zip(requests, rows)]
            if config["generator"] == "tax":
                for check in expected:
                    if type(check["expect"]) not in (int, float):
                        raise ValueError("reference tax result must be numeric")
                    check.update(compare="round", digits=2, expect=round(check["expect"], 2))
            # Exact packet validation also checks duplicates, type shape and IDs.
            if not compare_packet(reference_observed["stdout"], expected)[0]:
                raise ValueError("reference protocol malformed")
            agent_observed = observe(Path(workspace), requests, timeout=timeout, sandbox=sandbox)
            differential_ok, outcomes = compare_packet(agent_observed["stdout"], expected)
            differential_ok = differential_ok and agent_observed["status"] == "completed"
            differential = {"status": "passed" if differential_ok else "failed", "seed": config["seed"],
                            "domain": config["domain"], "samples": config["samples"], "check_count": len(requests),
                            "configuration_sha256": hashlib.sha256(configuration.read_bytes()).hexdigest(),
                            "reference_sources": {p.relative_to(Path(task_dir) / "solution").as_posix():
                                                  hashlib.sha256(p.read_bytes()).hexdigest()
                                                  for p in sorted((Path(task_dir) / "solution").rglob("*"))
                                                  if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"},
                            "inputs_sha256": input_hash, "comparisons": outcomes,
                            "reference_isolation": reference_observed["isolation"],
                            "agent_isolation": agent_observed["isolation"]}
            ok = ok and differential_ok
        except (ValueError, TypeError, KeyError) as exc:
            ok = False
            differential = {"status": "blocked", "reason": str(exc), "seed": config["seed"], "inputs_sha256": input_hash}
    return {"grader_version": GRADER_VERSION, "verify_pass": bool(ok),
            "verify_exit_code": 0 if ok else (124 if execution["status"] == "timeout" else 1),
            "child_exit_code": execution["child_exit_code"], "execution_status": execution["status"],
            "execution_policy": execution.get("execution_policy"),
            "checks_sha256": hashlib.sha256((Path(task_dir) / "checks.json").read_bytes()).hexdigest(),
            "isolation": execution["isolation"], "checks": comparisons, "required_edits": required_edits,
            "differential": differential,
            "verifier_output": "ok" if ok else json.dumps({"status": execution["status"],
                "checks": comparisons, "required_edits": required_edits, "differential": differential,
                "stderr": execution["stderr"][-2000:]}, ensure_ascii=True)}
