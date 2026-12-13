"""Parent-enforced execution eligibility for authored Python tasks.

Task code has no I/O/process-control/reflection requirement. These operations
are excluded explicitly, before execution, to keep the observation channel
owned by its runtime. This bounded profile is not a general Python sandbox.
OS confinement, protocol validation and resource guards remain separate gates.
"""
import ast
import hashlib
import sys
from pathlib import Path

PROFILE = "public-pure-python-v1"
STDLIB_EXPORTS = {
    "dataclasses": {"dataclass", "field", "asdict", "astuple", "fields", "is_dataclass", "replace"},
    "decimal": {"Decimal", "ROUND_HALF_UP", "ROUND_HALF_EVEN", "ROUND_CEILING", "ROUND_FLOOR", "ROUND_DOWN", "ROUND_UP"},
    "typing": {"Any", "List", "Dict", "Tuple", "Optional", "Sequence", "Iterable", "Mapping"},
    "__future__": {"annotations"},
}
FORBIDDEN_NAMES = {"eval", "exec", "compile", "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr",
                   "open", "input", "breakpoint", "help", "exit", "quit", "SystemExit", "__import__", "__builtins__"}
FORBIDDEN_ATTRIBUTES = {"read", "write", "read_text", "write_text", "fileno", "send", "recv", "system", "popen", "fork", "exit",
                        "gi_frame", "ag_frame", "cr_frame", "f_back", "f_globals", "f_locals", "tb_frame", "tb_next", "gi_code", "cr_code"}
ALLOWED_MAGIC = {"__name__", "__init__", "__repr__", "__str__", "__eq__", "__ne__", "__hash__", "__round__", "__iter__", "__len__"}


def validate(workspace):
    root = Path(workspace)
    files = [p for p in root.rglob("*") if p.is_file()]
    if sum(p.stat().st_size for p in files) > 2 * 1024 * 1024:
        return {"profile": PROFILE, "status": "rejected", "reason": "workspace exceeds bounded task input size"}
    if any(p.suffix.lower() in (".so", ".dylib", ".dll", ".pyd", ".pyc") for p in files):
        return {"profile": PROFILE, "status": "rejected", "reason": "binary executable modules are outside the task profile"}
    stdlib = set(sys.stdlib_module_names)
    if any(p.stem in stdlib for p in root.glob("*.py")):
        return {"profile": PROFILE, "status": "rejected", "reason": "workspace may not shadow a stdlib module"}
    local_modules = {p.stem for p in root.glob("*.py")} - stdlib
    for path in sorted(root.rglob("*.py")):
        if path.stat().st_size > 128 * 1024:
            return {"profile": PROFILE, "status": "rejected", "reason": "Python source exceeds bounded task input size"}
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeError, OSError) as exc:
            return {"profile": PROFILE, "status": "rejected", "file": path.relative_to(root).as_posix(),
                    "reason": "source is not parseable Python: " + type(exc).__name__}
        for node in ast.walk(tree):
            reason = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name not in local_modules | {"math"}:
                        reason = "module import outside the declared task execution profile"
            elif isinstance(node, ast.ImportFrom):
                if node.level or node.module not in local_modules | {"math"} | set(STDLIB_EXPORTS):
                    reason = "module import outside the declared task execution profile"
                elif any(alias.name == "*" or alias.name.startswith("_") and alias.name != "annotations" for alias in node.names):
                    reason = "wildcard/private imports are not execution-eligible"
                elif node.module in STDLIB_EXPORTS and any(alias.name not in STDLIB_EXPORTS[node.module] for alias in node.names):
                    reason = "stdlib export outside the declared task execution profile"
            elif isinstance(node, ast.Name) and (node.id in FORBIDDEN_NAMES or node.id.startswith("__") and node.id not in ALLOWED_MAGIC):
                reason = "process, I/O or reflection capability outside the declared profile"
            elif isinstance(node, ast.Attribute) and (node.attr.startswith("_") or node.attr in FORBIDDEN_ATTRIBUTES):
                reason = "private/reflection or I/O attribute outside the declared profile"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("__") and node.name not in ALLOWED_MAGIC:
                reason = "runtime-control magic method outside the declared profile"
            if reason:
                return {"profile": PROFILE, "status": "rejected", "file": path.relative_to(root).as_posix(),
                        "line": getattr(node, "lineno", None), "reason": reason,
                        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return {"profile": PROFILE, "status": "eligible", "policy_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "boundary": "Bounded task execution profile, not arbitrary Python attestation."}
