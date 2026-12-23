"""Fail-closed Docker execution for authored restricted Python tasks.

This is a process and filesystem boundary, not an arbitrary-Python sandbox or
an attestation that a malicious interpreter cannot forge observations.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid


IMAGE_REF = (
    "docker.io/library/python:3.12.15-slim-bookworm"
    "@sha256:34386ef0cb081344d7ec1c103ba398e6e9f64e9ab3a1509accc92a4e24a07258"
)
OUTPUT_LIMIT = 1024 * 1024
MEMORY_LIMIT = "512m"
CPU_LIMIT = "1.0"
PIDS_LIMIT = 64
WALL_TIMEOUT = 30.0
CLI_TIMEOUT = 12.0


def _docker() -> str | None:
    return shutil.which("docker")


def _run(args: list[str], *, timeout: float = CLI_TIMEOUT) -> subprocess.CompletedProcess:
    """Call Docker on the host; never pass host environment values to a child."""
    cli = _docker()
    if not cli:
        raise FileNotFoundError("Docker CLI is unavailable")
    return subprocess.run([cli, *args], capture_output=True, timeout=timeout, check=False)


def _json(data: bytes) -> dict:
    return json.loads(data.decode("utf-8"))


def _endpoint_identity() -> dict:
    """Resolve Docker's selected endpoint without returning its private socket path."""
    if platform.system() == "Windows":
        return {"context_name": None, "endpoint_type": "unsupported-windows"}
    try:
        context_override = os.environ.get("DOCKER_CONTEXT")
        host_override = os.environ.get("DOCKER_HOST")
        context = None
        if context_override:
            context = context_override
        elif not host_override:
            shown = _run(["context", "show"])
            if shown.returncode == 0:
                context = shown.stdout.decode(errors="replace").strip()
        if context:
            inspected = _run(["context", "inspect", context, "--format", "{{json .Endpoints.docker.Host}}"])
            if inspected.returncode != 0:
                return {"context_name": context, "endpoint_type": "unresolved"}
            endpoint = json.loads(inspected.stdout.decode("utf-8"))
        else:
            endpoint = host_override
        if not isinstance(endpoint, str) or not endpoint:
            return {"context_name": context, "endpoint_type": "unresolved"}
        if endpoint.startswith("unix://"):
            return {"context_name": context, "endpoint_type": "local-unix"}
        if endpoint.startswith("/"):
            return {"context_name": context, "endpoint_type": "local-unix"}
        return {"context_name": context, "endpoint_type": "unsupported-remote"}
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
        return {"context_name": None, "endpoint_type": "unresolved"}


def backend_status() -> dict:
    """Report daemon and already-present pinned image state. This never pulls."""
    result = {
        "ready": False,
        "docker_cli": _docker(),
        "host_platform": {"system": platform.system(), "machine": platform.machine()},
        "server": None,
        "image_ref": IMAGE_REF,
        "image_id": None,
        "repo_digests": [],
        "platform": None,
        "context_name": None,
        "endpoint_type": None,
        "reason": None,
    }
    if not result["docker_cli"]:
        result["reason"] = "Docker CLI unavailable"
        return result
    if platform.system() == "Windows":
        result["reason"] = "Windows Docker client orchestration is not qualified"
        return result
    try:
        endpoint = _endpoint_identity()
        result.update(endpoint)
        if endpoint["endpoint_type"] != "local-unix":
            result["reason"] = "Docker endpoint must resolve to a local Unix socket"
            return result
        server = _run(["version", "--format", "{{json .Server}}"])
        if server.returncode != 0:
            result["reason"] = "Docker daemon unavailable (CLI exit %d)" % server.returncode
            return result
        result["server"] = _json(server.stdout)
        if result["server"].get("Os") != "linux":
            result["reason"] = "Docker server must run Linux containers"
            return result
        image = _run(["image", "inspect", "--format", "{{json .}}", IMAGE_REF])
        if image.returncode != 0:
            result["reason"] = "pinned Docker image is not prepared locally"
            return result
        inspected = _json(image.stdout)
        result["image_id"] = inspected.get("Id")
        raw_digests = inspected.get("RepoDigests") or []
        result["platform"] = "%s/%s" % (inspected.get("Os", "unknown"), inspected.get("Architecture", "unknown"))
        pinned_digest = IMAGE_REF.split("@", 1)[1]
        python_suffix = "@" + pinned_digest
        has_official_digest = any(
            item == "python" + python_suffix or
            item == "docker.io/library/python" + python_suffix or
            item.endswith("/library/python" + python_suffix)
            for item in raw_digests
        )
        result["repo_digests"] = ["docker.io/library/python" + python_suffix] if has_official_digest else []
        if not has_official_digest:
            result["reason"] = "local image does not report the pinned official repository digest"
            return result
        if not result["image_id"]:
            result["reason"] = "Docker image inspection returned no image ID"
            return result
        result["ready"] = True
        return result
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError) as exc:
        result["reason"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])
        return result


def prepare_image() -> dict:
    """Explicit opt-in image pull for setup; grade-time execution never pulls."""
    current = backend_status()
    if current["endpoint_type"] != "local-unix" or (current["server"] or {}).get("Os") != "linux":
        return {**current, "pull_status": "blocked"}
    try:
        pulled = _run(["pull", IMAGE_REF], timeout=900)
        status = backend_status()
        status["pull_status"] = "completed" if pulled.returncode == 0 and status["ready"] else "failed"
        status["pull_output"] = pulled.stdout.decode(errors="replace")[-1000:]
        status["pull_error"] = pulled.stderr.decode(errors="replace")[-1000:]
        if pulled.returncode != 0 and not status.get("reason"):
            status["reason"] = "docker pull exited %d" % pulled.returncode
        return status
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**backend_status(), "pull_status": "failed",
                "reason": "%s: %s" % (type(exc).__name__, str(exc)[:300])}


def _blocked(reason: str, identity: dict | None = None) -> dict:
    return {
        "status": "blocked", "stdout": "", "stderr": "Docker execution blocked: " + reason,
        "child_exit_code": None,
        "isolation": {"sandbox": "unavailable", "backend": "docker", "degraded": True,
                      "image_ref": IMAGE_REF, **(identity or {}), "reason": reason},
    }


def _make_accessible(root: Path, *, writable: bool) -> None:
    """Expose only the disposable copied tree to the fixed unprivileged UID."""
    root = root.resolve(strict=True)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("mount root must be a real directory")
    for current, dirs, files in os.walk(root, followlinks=False):
        here = Path(current)
        for name in dirs + files:
            item = here / name
            if item.is_symlink() or not (item.is_dir() or item.is_file()):
                raise ValueError("mount tree contains a symlink or non-regular entry")
        if writable:
            here.chmod((here.stat().st_mode & 0o777) | 0o777)
            for name in files:
                item = here / name
                item.chmod(0o666)  # The copied source can be owner-readable only.
        else:
            here.chmod((here.stat().st_mode & 0o777) | 0o555)
            for name in files:
                item = here / name
                item.chmod((item.stat().st_mode & 0o444) | 0o444)


def _container_command(command: list[str], workspace: Path, runtime: Path) -> list[str]:
    """Translate the host Python executable and the two permitted mount roots."""
    if not isinstance(command, list) or not command or not all(type(arg) is str for arg in command):
        raise ValueError("Docker backend requires a Python argv list")
    try:
        executable = Path(command[0]).resolve(strict=True)
    except OSError as exc:
        raise ValueError("host Python executable is unresolved") from exc
    if executable != Path(sys.executable).resolve(strict=True):
        raise ValueError("Docker backend supports only the host Python executable")
    if "-I" not in command or "-B" not in command:
        raise ValueError("Docker backend requires isolated, bytecode-free Python flags")
    host_roots = ((str(workspace.resolve(strict=True)), "/workspace"),
                  (str(runtime.resolve(strict=True)), "/grader-runtime"))
    translated = ["/usr/local/bin/python"]
    for value in command[1:]:
        replacement = value
        for source, target in host_roots:
            if value == source:
                replacement = target
                break
            if value.startswith(source + os.sep):
                replacement = target + value[len(source):].replace(os.sep, "/")
                break
        translated.append(replacement)
    return translated


def _container_config(name: str, workspace: Path, runtime: Path) -> tuple[dict | None, list[str]]:
    """Read back and check the daemon's effective limits before starting code."""
    inspected = _run(["inspect", "--format", "{{json .}}", name])
    if inspected.returncode != 0:
        return None, ["container inspect failed before execution"]
    try:
        data = _json(inspected.stdout)
    except (ValueError, json.JSONDecodeError):
        return None, ["container inspect returned invalid JSON"]
    host = data.get("HostConfig") or {}
    config = data.get("Config") or {}
    mounts = data.get("Mounts") or []
    ulimits = {entry.get("Name"): entry for entry in (host.get("Ulimits") or [])}
    env_keys = sorted(item.split("=", 1)[0] for item in (config.get("Env") or []) if "=" in item)
    destinations = {entry.get("Destination"): (entry.get("Source"), entry.get("RW")) for entry in mounts}
    checks = {
        "read_only_root": host.get("ReadonlyRootfs") is True,
        "network_none": host.get("NetworkMode") == "none",
        "nonroot_user": config.get("User") == "65534:65534",
        "all_capabilities_dropped": "ALL" in (host.get("CapDrop") or []),
        "no_new_privileges": any("no-new-privileges" in opt for opt in (host.get("SecurityOpt") or [])),
        "memory_limit": host.get("Memory") == 536870912,
        "swap_capped_to_memory": host.get("MemorySwap") == 536870912,
        "one_cpu_quota": (host.get("CpuQuota") == 100000 and host.get("CpuPeriod") == 100000)
                         or host.get("NanoCpus") == 1000000000,
        "cpu_time_limit": (ulimits.get("cpu") or {}).get("Soft") == 25 and
                          (ulimits.get("cpu") or {}).get("Hard") == 25,
        "file_size_limit": (ulimits.get("fsize") or {}).get("Soft") == 1048577 and
                           (ulimits.get("fsize") or {}).get("Hard") == 1048577,
        "file_descriptor_limit": (ulimits.get("nofile") or {}).get("Soft") == 64 and
                                 (ulimits.get("nofile") or {}).get("Hard") == 64,
        "pids_limit": host.get("PidsLimit") == PIDS_LIMIT,
        "workspace_only_readwrite_mount": destinations.get("/workspace") == (str(workspace), True),
        "runtime_only_readonly_mount": destinations.get("/grader-runtime") == (str(runtime), False),
        "no_extra_mounts": len(mounts) == 2,
        "bounded_tmpfs": "/tmp" in (host.get("Tmpfs") or {}) and host.get("ShmSize") == 1048576,
    }
    effective = {
        "id": data.get("Id"), "state": data.get("State"), "config_user": config.get("User"),
        "container_env_keys": env_keys,
        "host_config": {key: host.get(key) for key in
                        ("ReadonlyRootfs", "NetworkMode", "CapDrop", "SecurityOpt", "Memory",
                         "MemorySwap", "CpuQuota", "CpuPeriod", "PidsLimit", "Tmpfs", "ShmSize",
                         "NanoCpus", "Ulimits", "LogConfig")},
        "mounts": [{"destination": entry.get("Destination"), "read_write": entry.get("RW"),
                    "mode": entry.get("Mode")} for entry in mounts],
        "checks": checks,
    }
    return effective, [name for name, passed in checks.items() if not passed]


def _append(buffer: bytearray, chunk: bytes) -> bool:
    remaining = max(0, OUTPUT_LIMIT - len(buffer))
    buffer.extend(chunk[:remaining])
    return len(chunk) > remaining


def _capture_attached(process: subprocess.Popen, timeout: float, request: bytes) -> tuple[str, bytes, bytes]:
    """Drain both streams without deadlock, retain a bounded prefix, and enforce wall time."""
    assert process.stdout and process.stderr
    assert process.stdin
    output = {"stdout": bytearray(), "stderr": bytearray()}
    def send_request() -> None:
        try:
            process.stdin.write(request)
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
    sender = threading.Thread(target=send_request, name="docker-child-stdin", daemon=True)
    sender.start()
    selector = selectors.DefaultSelector()
    for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ, name)
    deadline = time.monotonic() + timeout
    status = "completed"
    oversized = False
    while selector.get_map():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            status = "timeout"
            break
        for key, _ in selector.select(min(remaining, 0.1)):
            try:
                chunk = os.read(key.fileobj.fileno(), 65536)
            except BlockingIOError:
                continue
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            if _append(output[key.data], chunk):
                oversized = True
                status = "output-limit"
                break
        if status != "completed":
            break
        if process.poll() is not None and not selector.get_map():
            break
    selector.close()
    if status == "completed":
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            status = "timeout"
    if status != "completed" or process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    for stream in (process.stdout, process.stderr, process.stdin):
        if stream is not None and not stream.closed:
            stream.close()
    if oversized:
        status = "output-limit"
    return status, bytes(output["stdout"]), bytes(output["stderr"])


def execute(command: list[str], *, workspace: Path, runtime: Path,
            request: bytes = b"", timeout: float = 30) -> dict:
    """Run one child in a disposable, bounded, no-network Docker container."""
    if len(request) > 65536:
        raise ValueError("child request exceeds bounded protocol")
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number")
    identity = backend_status()
    if not identity["ready"]:
        return _blocked(identity.get("reason") or "Docker backend unavailable", identity)
    try:
        work = Path(workspace).resolve(strict=True)
        run = Path(runtime).resolve(strict=True)
        if work == run or work in run.parents or run in work.parents:
            raise ValueError("workspace and runtime mounts must be disjoint")
        if "," in str(work) or "," in str(run):
            raise ValueError("Docker bind paths cannot contain commas")
        _make_accessible(work, writable=True)
        _make_accessible(run, writable=False)
        argv = _container_command(command, work, run)
    except (OSError, ValueError) as exc:
        return _blocked(str(exc), identity)

    name = "vd-grader-" + uuid.uuid4().hex
    create_attempted = False
    cleanup = {"attempted": False, "confirmed": False, "error": None}
    result = None
    try:
        create_args = [
            "create", "--pull=never", "--name", name, "--interactive", "--network", "none", "--ipc", "private",
            "--read-only", "--user", "65534:65534", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--memory", MEMORY_LIMIT,
            "--memory-swap", MEMORY_LIMIT, "--cpus", CPU_LIMIT,
            "--pids-limit", str(PIDS_LIMIT), "--shm-size", "1m",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777",
            "--ulimit", "cpu=25:25", "--ulimit", "fsize=1048577:1048577",
            "--ulimit", "nofile=64:64", "--ulimit", "core=0:0",
            "--log-driver", "none", "--workdir", "/workspace",
            "--env", "PATH=/usr/local/bin:/usr/bin:/bin", "--env", "LANG=C",
            "--env", "LC_ALL=C", "--env", "PYTHONDONTWRITEBYTECODE=1",
            "--env", "PYTHONNOUSERSITE=1",
            "--mount", "type=bind,src=%s,dst=/grader-runtime,readonly" % run,
            "--mount", "type=bind,src=%s,dst=/workspace" % work,
            IMAGE_REF, *argv,
        ]
        create_attempted = True
        created_result = _run(create_args)
        if created_result.returncode != 0:
            return _blocked(created_result.stderr.decode(errors="replace")[-500:].strip() or "container create failed", identity)
        effective_config, failed_checks = _container_config(name, work, run)
        if failed_checks:
            result = _blocked("container configuration failed closed checks: " + ", ".join(failed_checks), identity)
            result["isolation"]["effective_container_config"] = effective_config
            return result
        started = subprocess.Popen([identity["docker_cli"], "start", "--attach", "--interactive", name],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True, close_fds=True)
        status, stdout, stderr = _capture_attached(started, min(float(timeout), WALL_TIMEOUT), request)
        exit_code = None
        if status == "completed":
            inspected = _run(["inspect", "--format", "{{json .State}}", name])
            if inspected.returncode == 0:
                try:
                    final_state = _json(inspected.stdout)
                    if final_state.get("Status") != "exited" or final_state.get("Error"):
                        status = "blocked"
                    else:
                        exit_code = int(final_state["ExitCode"])
                except ValueError:
                    status = "blocked"
                except (KeyError, TypeError):
                    status = "blocked"
            else:
                status = "blocked"
        result = {
            "status": status, "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"), "child_exit_code": exit_code,
            "isolation": {
                "sandbox": "enforced", "backend": "docker", "degraded": False,
                "network": "denied", "writes": "workspace-only", "reads": "image-runtime-and-workspace",
                "environment_keys": effective_config.get("container_env_keys", []),
                "python_isolated": True, "image_ref": identity["image_ref"],
                "image_id": identity["image_id"], "repo_digests": identity["repo_digests"],
                "platform": identity["platform"], "server": identity["server"],
                "context_name": identity["context_name"],
                "endpoint_type": identity["endpoint_type"],
                "host_platform": identity["host_platform"],
                "python_runtime": "Python 3.12.15 at /usr/local/bin/python (official digest-pinned image)",
                "effective_container_config": effective_config,
                "container_name": name,
                "resource_limits": {"memory": MEMORY_LIMIT, "memory_swap": MEMORY_LIMIT,
                                    "cpus": CPU_LIMIT, "pids": PIDS_LIMIT,
                                    "cpu_seconds": 25, "output_bytes_per_stream": OUTPUT_LIMIT,
                                    "wall_seconds": min(float(timeout), WALL_TIMEOUT)},
            },
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = _blocked("%s: %s" % (type(exc).__name__, str(exc)[:300]), identity)
    finally:
        if create_attempted:
            cleanup["attempted"] = True
            try:
                removed = _run(["rm", "--force", name], timeout=CLI_TIMEOUT)
                cleanup["confirmed"] = removed.returncode == 0
                if removed.returncode != 0:
                    cleanup["error"] = removed.stderr.decode(errors="replace")[-300:].strip() or "docker rm failed"
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        if result is not None:
            result["isolation"]["container_cleanup"] = cleanup
    if not cleanup["confirmed"]:
        prior = result.get("stderr", "").strip() if result else ""
        reason = ((prior + "; ") if prior else "") + "container cleanup could not be confirmed"
        return _blocked(reason, {**identity, "container_cleanup": cleanup})
    return result or _blocked("Docker execution ended without a result", identity)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "prepare"))
    args = parser.parse_args()
    report = backend_status() if args.action == "status" else prepare_image()
    print(json.dumps(report, sort_keys=True, indent=2))
    raise SystemExit(0 if report.get("ready") else 2)
