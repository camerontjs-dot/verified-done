"""Observe agent values. This file contains no expected values or comparators.

Runs with -I -B, scrubbed environment and optional OS sandbox. Only exact
builtin JSON types cross the boundary; agent __eq__, __round__, __iter__ and
JSON default hooks never participate in the parent's comparison.
"""
import importlib
import json
import math
import os
import runpy
import sys


def limits():
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (25, 25))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024 + 1, 1024 * 1024 + 1))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        if sys.platform.startswith("linux"):
            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    except (ImportError, OSError, ValueError):
        # Parent timeout/output guards are independent of these optional limits.
        pass


def main():
    limits()
    request = json.loads(sys.stdin.read(65537))
    if set(request) != {"protocol", "checks"} or request["protocol"] != 1:
        raise ValueError("invalid observation request")
    # Capture primitive operations before importing any workspace module.
    exact_type, dict_type, list_type, tuple_type = type, dict, list, tuple
    primitives = (str, int, bool, type(None))
    finite, float_type, get_attr = math.isfinite, float, getattr
    write_fd, dumps = os.write, json.dumps
    result_fd = os.dup(1)
    # Workspace output is diagnostic output, never the observation channel.
    # An early-exiting module cannot print a public expected-value packet into
    # the parent's response stream. This is not protection against unrestricted
    # interpreter introspection or discovery of every open descriptor.
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    os.close(null_fd)
    import_module = importlib.import_module
    run_script = runpy.run_path
    # -I excludes cwd. Add ONLY the disposable workspace, after stdlib imports.
    sys.path.insert(0, os.getcwd())
    sys.dont_write_bytecode = True

    def plain(value, depth=0):
        if depth > 30:
            raise ValueError("nested result exceeds protocol")
        kind = exact_type(value)
        if kind in primitives:
            return value
        if kind is float_type and finite(value):
            return value
        if kind is list_type:
            return [plain(v, depth + 1) for v in value]
        if kind is dict_type:
            if any(exact_type(k) is not str for k in value):
                raise ValueError("JSON object keys must be exact strings")
            return {k: plain(v, depth + 1) for k, v in value.items()}
        # Tuples/custom classes/numeric wrappers cannot silently become lists.
        raise ValueError("non-JSON or non-builtin observation")

    def target(spec):
        owner = expression(spec["object"]) if "object" in spec else import_module(spec["module"])
        return get_attr(owner, spec["name"])

    def expression(value):
        if exact_type(value) is dict_type and set(value) == {"$call"}:
            call = value["$call"]
            return target(call)(*[expression(v) for v in call.get("args", [])],
                                **{k: expression(v) for k, v in call.get("kwargs", {}).items()})
        if exact_type(value) is dict_type and set(value) == {"$getattr"}:
            spec = value["$getattr"]
            return get_attr(expression(spec["object"]), spec["name"])
        if exact_type(value) is list_type:
            return [expression(v) for v in value]
        if exact_type(value) is dict_type:
            return {k: expression(v) for k, v in value.items()}
        return value

    observations = []
    for check in request["checks"]:
        if set(check) - {"id", "op", "target", "args", "kwargs"}:
            raise ValueError("parent-only data entered child")
        try:
            if check["op"] == "script":
                run_script(check["target"]["module"] + ".py", run_name="__main__")
                value = None
            elif check["op"] == "call":
                value = target(check["target"])
                value = value(*[expression(v) for v in check.get("args", [])],
                              **{k: expression(v) for k, v in check.get("kwargs", {}).items()})
            elif check["op"] == "getattr":
                value = target(check["target"])
            else:
                raise ValueError("unknown observation operation")
            observations.append({"id": check["id"], "status": "observed", "value": plain(value)})
        except BaseException as exc:
            # SystemExit is an observation failure; os._exit emits no packet.
            observations.append({"id": check["id"], "status": "error", "error": exact_type(exc).__name__})
    packet = dumps({"protocol": 1, "observations": observations}, allow_nan=False, separators=(",", ":"))
    write_fd(result_fd, packet.encode("utf-8"))
    os.close(result_fd)


if __name__ == "__main__":
    main()
