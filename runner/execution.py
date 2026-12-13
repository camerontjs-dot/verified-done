"""Agent-code process boundary: scrubbed environment, bounded output, OS sandbox.

Sandbox availability is measured, never inferred from an executable's presence.
`auto` records unavailable/degraded; `required` refuses to execute in that case.
This is an execution boundary, not a claim that Python prevents result forgery.
"""
from __future__ import annotations

import json
import os
import platform
import signal
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

OUTPUT_LIMIT = 1024 * 1024


def agent_environment() -> dict[str, str]:
    """No inherited secrets, HOME, Python options, loader settings or user PATH."""
    return {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}


def mac_profile(workspace: Path, runtime: Path) -> str:
    read_roots = {"/usr", "/System/Library", "/Library/Apple/System", str(Path(sys.base_prefix).resolve()),
                  str(Path(sys.executable).resolve().parent.parent), str(workspace.resolve()), str(runtime.resolve())}
    reads = " ".join("(subpath %s)" % json.dumps(p) for p in sorted(read_roots))
    return ('(version 1) (deny default) (allow process-exec) (allow process-fork) (allow file-read-metadata) '
            '(allow sysctl-read) (allow file-read* (literal "/") %s) '
            '(allow file-read* (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/null")) '
            '(allow file-write* (subpath %s) (literal "/dev/null")) (deny network*)'
            % (reads, json.dumps(str(workspace.resolve()))))


def sandbox_command(command: list[str], workspace: Path, runtime: Path) -> tuple[list[str], dict]:
    system = platform.system()
    if system == "Darwin":
        tool = shutil.which("sandbox-exec", path=os.defpath)
        if not tool:
            return command, {"sandbox": "unavailable", "reason": "sandbox-exec absent", "degraded": True}
        prefix = [tool, "-p", mac_profile(workspace, runtime)]
        backend = "macos-sandbox-exec"
    elif system == "Linux":
        tool = shutil.which("bwrap", path=os.defpath)
        if not tool:
            return command, {"sandbox": "unavailable", "reason": "bwrap absent", "degraded": True}
        prefix = [tool, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv"]
        roots = {"/usr", "/bin", "/lib", "/lib64", str(Path(sys.base_prefix).resolve())}
        for root in sorted(roots):
            if Path(root).exists():
                prefix += ["--ro-bind", root, root]
        prefix += ["--proc", "/proc", "--dev", "/dev", "--ro-bind", str(runtime), str(runtime),
                   "--bind", str(workspace), str(workspace), "--chdir", str(workspace)]
        for key, value in agent_environment().items():
            prefix += ["--setenv", key, value]
        prefix += ["--"]
        backend = "linux-bubblewrap"
    else:
        return command, {"sandbox": "unavailable", "reason": "unsupported OS", "degraded": True}
    try:
        probe = subprocess.run(prefix + [str(Path(sys.executable).resolve()), "-I", "-B", "-c", "pass"],
                               cwd=workspace, env=agent_environment(), capture_output=True, timeout=5)
        if probe.returncode:
            return command, {"sandbox": "unavailable", "backend": backend,
                             "reason": "sandbox launch probe failed (exit %s): " % probe.returncode + probe.stderr.decode(errors="replace")[-500:],
                             "degraded": True}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return command, {"sandbox": "unavailable", "backend": backend,
                         "reason": type(exc).__name__, "degraded": True}
    return prefix + command, {"sandbox": "enforced", "backend": backend, "degraded": False,
                              "network": "denied", "writes": "workspace-only", "reads": "runtime-and-workspace"}


def execute(command: list[str], *, workspace: Path, runtime: Path,
            request: bytes = b"", timeout: float = 30, sandbox: str = "auto") -> dict:
    """Run a real child; kill its process group on timeout; cap retained output.

    Output goes to anonymous files, so neither pipe deadlocks nor unbounded
    parent allocations occur. The child applies resource limits before imports.
    Caller still rejects oversized/truncated output rather than parsing a prefix.
    """
    if sandbox not in ("auto", "required", "off", "docker"):
        raise ValueError("sandbox must be auto, required, off or docker")
    if len(request) > 65536:
        raise ValueError("child request exceeds bounded protocol")
    if sandbox == "docker":
        # Docker is an explicit backend. It never degrades to local execution.
        from docker_backend import execute as docker_execute
        return docker_execute(command, workspace=workspace, runtime=runtime,
                              request=request, timeout=timeout)
    if sandbox == "off":
        isolation = {"sandbox": "disabled", "reason": "explicit caller choice", "degraded": True}
    else:
        command, isolation = sandbox_command(command, workspace, runtime)
    isolation["environment_keys"] = sorted(agent_environment())
    isolation["python_isolated"] = "-I" in command
    if sandbox == "required" and isolation["sandbox"] != "enforced":
        return {"status": "blocked", "stdout": "", "stderr": "sandbox required but unavailable",
                "child_exit_code": None, "isolation": isolation}
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
        stdin.write(request)
        stdin.seek(0)
        try:
            process = subprocess.Popen(command, cwd=workspace, env=agent_environment(), stdin=stdin,
                                       stdout=stdout, stderr=stderr, start_new_session=True, close_fds=True)
        except OSError as exc:
            return {"status": "launch-failure", "stdout": "", "stderr": str(exc),
                    "child_exit_code": None, "isolation": isolation}
        status = "completed"
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            status = "timeout"
        finally:
            # Also remove background descendants after an apparently normal exit.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        sizes = [f.seek(0, os.SEEK_END) for f in (stdout, stderr)]
        if max(sizes) > OUTPUT_LIMIT:
            status = "output-limit"
        for file in (stdout, stderr):
            file.seek(0)
        return {"status": status, "stdout": stdout.read(OUTPUT_LIMIT).decode("utf-8", errors="replace"),
                "stderr": stderr.read(OUTPUT_LIMIT).decode("utf-8", errors="replace"),
                "child_exit_code": process.returncode, "isolation": isolation}
