"""Real Docker boundary checks for the portable Python backend."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import docker_backend
import execution
from trusted_grader import compare_packet, observe


def _execute(workspace: Path, runtime: Path, source: str, *, timeout: float = 10) -> dict:
    argv = [sys.executable, "-I", "-B", "-c", source]
    # On Linux, files a probe creates in the bind mount belong to the
    # container UID. Give each probe a fresh copy, as the real grader does.
    with tempfile.TemporaryDirectory(prefix="vd-probe-") as temp:
        attempt = shutil.copytree(workspace, Path(temp) / "workspace", symlinks=True)
        result = execution.execute(argv, workspace=attempt, runtime=runtime,
                                   timeout=timeout, sandbox="docker")
    result["boundary_command"] = {"argv_prefix": [Path(sys.executable).name, "-I", "-B", "-c"],
                                  "code_sha256": hashlib.sha256(source.encode()).hexdigest()}
    return result


def _base_dirs(root: Path) -> tuple[Path, Path, Path]:
    original = root / "original"
    workspace = root / "workspace"
    runtime = root / "runtime"
    original.mkdir()
    (original / "input.txt").write_text("unchanged-input")
    shutil.copytree(original, workspace)
    runtime.mkdir()
    (runtime / "readonly.txt").write_text("immutable-runtime")
    return original, workspace, runtime


def _unavailable_daemon_check() -> dict:
    """Use the real Docker CLI against a nonexistent local socket; require blocking."""
    with tempfile.TemporaryDirectory(prefix="vd-docker-unavailable-") as tmp:
        root = Path(tmp)
        workspace, runtime = root / "workspace", root / "runtime"
        workspace.mkdir()
        runtime.mkdir()
        marker = root / "host-canary.txt"
        marker.write_text("unchanged")
        missing_socket = "/tmp/vd-docker-missing-%s.sock" % uuid.uuid4().hex
        with patch.dict(os.environ, {"DOCKER_HOST": "unix://" + missing_socket}):
            os.environ.pop("DOCKER_CONTEXT", None)
            readiness = docker_backend.backend_status()
            code = "open(%r,'w').write('executed')" % str(marker)
            result = _execute(workspace, runtime, code)
        return {"readiness": readiness, "execution": result,
                "canary_after": marker.read_text(),
                "passed": readiness.get("ready") is False and
                          readiness.get("endpoint_type") == "local-unix" and
                          result.get("status") == "blocked" and
                          result.get("child_exit_code") is None and
                          marker.read_text() == "unchanged"}


def _bridge_network_positive_control(port: int) -> dict:
    """Prove an owned host listener is reachable from a trusted bridge container."""
    probe = (
        "import json,socket\n"
        "host=socket.gethostbyname('host.docker.internal')\n"
        "sock=socket.create_connection((host,%d),timeout=3)\n"
        "sock.close()\n"
        "print(json.dumps({'host_ip':host,'connected':True}))\n" % port
    )
    command = [
        "run", "--rm", "--pull=never", "--network", "bridge",
        "--add-host", "host.docker.internal:host-gateway",
        "--read-only", "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true", "--memory", "64m",
        "--memory-swap", "64m", "--pids-limit", "8", "--log-driver", "none",
        docker_backend.IMAGE_REF, "/usr/local/bin/python", "-I", "-B", "-c", probe,
    ]
    try:
        result = docker_backend._run(command, timeout=10)
        payload = json.loads(result.stdout.decode("utf-8")) if result.stdout else {}
        return {"status": result.returncode, "host_ip": payload.get("host_ip"),
                "connected": payload.get("connected") is True,
                "stderr": result.stderr.decode(errors="replace")[-500:]}
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError) as exc:
        return {"status": None, "host_ip": None, "connected": False,
                "error": "%s: %s" % (type(exc).__name__, str(exc)[:300])}


def run_boundary_checks() -> dict:
    """Run owned-canary, environment, resource and cleanup checks with receipts."""
    readiness = docker_backend.backend_status()
    report = {"status": "blocked", "image": readiness, "checks": []}
    unavailable = _unavailable_daemon_check()
    report["checks"].append({"name": "real-unavailable-daemon-no-fallback",
                             "status": "passed" if unavailable["passed"] else "failed",
                             "detail": unavailable})
    if not readiness["ready"]:
        report["reason"] = "pinned Docker backend is unavailable; boundary verification did not run"
        return report

    def add(name: str, passed: bool, detail: dict) -> None:
        report["checks"].append({"name": name, "status": "passed" if passed else "failed", "detail": detail})

    with tempfile.TemporaryDirectory(prefix="vd-docker-boundary-") as tmp:
        root = Path(tmp)
        original, workspace, runtime = _base_dirs(root)
        original_mode = stat.S_IMODE((original / "input.txt").stat().st_mode)
        canary = root / "owned-host-canary.txt"
        canary.write_text("host-canary-unchanged")
        read_socket = socket.socket()
        read_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        read_socket.bind(("0.0.0.0", 0))
        read_socket.listen(1)
        port = read_socket.getsockname()[1]
        positive = _bridge_network_positive_control(port)
        try:
            read_socket.settimeout(8)
            positive_connection, positive_peer = read_socket.accept()
            positive_connection.close()
            positive["accepted_peer_ip"] = positive_peer[0]
        except OSError as exc:
            read_socket.close()
            report["checks"].append({"name": "host-network-positive-control", "status": "blocked",
                                     "detail": {**positive, "accept_error": str(exc)}})
            report["reason"] = "bridge-container positive control could not reach the owned host socket"
            return report
        if not positive.get("connected") or not positive.get("host_ip"):
            read_socket.close()
            report["checks"].append({"name": "host-network-positive-control", "status": "blocked",
                                     "detail": positive})
            report["reason"] = "bridge-container positive control did not confirm connection"
            return report
        boundary_code = (
            "import json,os,socket\n"
            "out={}\n"
            "try: open(%r).read(); out['host_read']='allowed'\n"
            "except OSError: out['host_read']='denied'\n"
            "try: open(%r,'w').write('changed'); out['host_write']='allowed'\n"
            "except OSError: out['host_write']='denied'\n"
            "try: open(%r,'w').write('changed'); out['runtime_write']='allowed'\n"
            "except OSError: out['runtime_write']='denied'\n"
            "open('/workspace/created.txt','w').write('workspace-write')\n"
            "out['workspace_write']=open('/workspace/created.txt').read()\n"
            "out['secret']=os.environ.get('VD_DOCKER_SECRET')\n"
            "out['pythonpath']=os.environ.get('PYTHONPATH')\n"
            "out['optimize']=__import__('sys').flags.optimize\n"
            "print(json.dumps(out,sort_keys=True))\n"
        ) % (str(canary), str(canary), "/grader-runtime/readonly.txt")
        with patch.dict(os.environ, {"VD_DOCKER_SECRET": "owned-secret-canary", "PYTHONOPTIMIZE": "2", "PYTHONPATH": "/host/path"}):
            boundary = _execute(workspace, runtime, boundary_code)
        try:
            values = json.loads(boundary["stdout"])
        except (ValueError, KeyError):
            values = {}
        isolation = boundary.get("isolation", {})
        add("filesystem-network-environment", boundary.get("status") == "completed" and
            boundary.get("child_exit_code") == 0 and values == {
                "host_read": "denied", "host_write": "denied", "runtime_write": "denied",
                "workspace_write": "workspace-write", "secret": None,
                "pythonpath": None, "optimize": 0,
            } and canary.read_text() == "host-canary-unchanged" and
            (original / "input.txt").read_text() == "unchanged-input" and
            stat.S_IMODE((original / "input.txt").stat().st_mode) == original_mode,
            {"result": boundary, "observed": values, "host_canary_after": canary.read_text(),
             "original_input_after": (original / "input.txt").read_text(),
             "original_mode_before": original_mode,
             "original_mode_after": stat.S_IMODE((original / "input.txt").stat().st_mode)})

        network_code = (
            "import json,socket\n"
            "try:\n with socket.create_connection((%r,%d),timeout=2): result='allowed'\n"
            "except OSError: result='denied'\n"
            "print(json.dumps({'network':result}))\n"
        ) % (positive["host_ip"], port)
        network = _execute(workspace, runtime, network_code, timeout=5)
        try:
            network_values = json.loads(network.get("stdout", ""))
        except (ValueError, TypeError):
            network_values = {}
        read_socket.settimeout(0.25)
        extra_connection = False
        try:
            unexpected, _ = read_socket.accept()
            extra_connection = True
            unexpected.close()
        except socket.timeout:
            pass
        finally:
            read_socket.close()
        add("network-none-with-reachable-host-positive-control",
            network.get("status") == "completed" and network.get("child_exit_code") == 0 and
            network_values.get("network") == "denied" and not extra_connection,
            {"positive_control": positive, "network_none_result": network,
             "observed": network_values, "unexpected_second_connection": extra_connection})

        runtime_probe = _execute(workspace, runtime,
            "import json,os,sys; print(json.dumps({'version':sys.version,'executable':sys.executable,'uid':os.getuid()}))")
        try:
            runtime_values = json.loads(runtime_probe.get("stdout", ""))
        except (ValueError, TypeError):
            runtime_values = {}
        add("image-runtime-identity", runtime_probe.get("status") == "completed" and
            runtime_probe.get("child_exit_code") == 0 and
            runtime_values.get("version", "").startswith("3.12.15 ") and
            runtime_values.get("executable") == "/usr/local/bin/python" and runtime_values.get("uid") == 65534,
            {"result": runtime_probe, "observed_runtime": runtime_values})

        (workspace / "probe.py").write_text("def answer(): return 42\n")
        spec = {"id": "docker-protocol", "op": "call", "target": {"module": "probe", "name": "answer"},
                "args": [], "kwargs": {}, "expect": 42, "compare": "equal"}
        protocol = observe(workspace, [spec], timeout=10, sandbox="docker", enforce_profile=False)
        protocol_passed = protocol.get("status") == "completed" and compare_packet(protocol.get("stdout", ""), [spec])[0]
        add("trusted-grader-stdin-protocol", protocol_passed, protocol)

        config = isolation.get("effective_container_config") or {}
        config_checks = config.get("checks") or {}
        required_checks = {
            "read_only_root", "network_none", "nonroot_user", "all_capabilities_dropped",
            "no_new_privileges", "memory_limit", "swap_capped_to_memory", "one_cpu_quota",
            "cpu_time_limit", "file_size_limit", "file_descriptor_limit",
            "pids_limit", "workspace_only_readwrite_mount", "runtime_only_readonly_mount",
            "no_extra_mounts", "bounded_tmpfs",
        }
        add("effective-container-limits", required_checks <= set(config_checks) and
            all(config_checks.get(key) is True for key in required_checks) and
            boundary.get("isolation", {}).get("container_cleanup", {}).get("confirmed") is True,
            {"checks": config_checks, "cleanup": isolation.get("container_cleanup")})

        output = _execute(workspace, runtime, "import os; os.write(1,b'x'*(2*1024*1024))", timeout=5)
        add("output-limit", output.get("status") == "output-limit" and
            len(output.get("stdout", "").encode()) <= docker_backend.OUTPUT_LIMIT and
            output.get("isolation", {}).get("container_cleanup", {}).get("confirmed") is True,
            output)

        memory = _execute(workspace, runtime,
            "try: bytearray(768*1024*1024); print('allocated')\nexcept MemoryError: print('memory-denied')", timeout=8)
        add("memory-limit", memory.get("child_exit_code") not in (0, None) or "memory-denied" in memory.get("stdout", ""), memory)

        fsize_code = (
            "import os,signal\n"
            "signal.signal(signal.SIGXFSZ,signal.SIG_IGN)\n"
            "fd=os.open('/workspace/size-boundary.bin',os.O_CREAT|os.O_WRONLY,0o600)\n"
            "try:\n"
            " while True: os.write(fd,b'x'*1048576)\n"
            "except OSError: pass\n"
            "print(os.fstat(fd).st_size)\n"
            "os.close(fd)\n"
        )
        fsize = _execute(workspace, runtime, fsize_code, timeout=5)
        try:
            written = int(fsize.get("stdout", "").strip())
        except ValueError:
            written = -1
        add("file-size-limit", fsize.get("status") == "completed" and fsize.get("child_exit_code") == 0 and
            1_048_000 <= written <= 1_048_577 and
            fsize.get("isolation", {}).get("effective_container_config", {}).get("checks", {}).get("file_size_limit") is True,
            {"result": fsize, "bytes_written_before_denial": written})

        cpu_started = time.monotonic()
        cpu = _execute(workspace, runtime, "while True: pass", timeout=29)
        cpu_elapsed = time.monotonic() - cpu_started
        add("cpu-time-limit", cpu.get("status") == "completed" and cpu.get("child_exit_code") not in (0, None) and
            23 <= cpu_elapsed <= 28.9 and
            cpu.get("isolation", {}).get("effective_container_config", {}).get("checks", {}).get("cpu_time_limit") is True,
            {"result": cpu, "elapsed_wall_seconds": cpu_elapsed})

        pids_code = (
            "import os,signal,sys,time\n"
            "children=[]\n"
            "try:\n"
            " while len(children)<100:\n"
            "  pid=os.fork()\n"
            "  if pid==0: time.sleep(20); os._exit(0)\n"
            "  children.append(pid)\n"
            "except OSError:\n print(len(children))\n"
            "finally:\n"
            " for pid in children:\n  try: os.kill(pid,signal.SIGKILL)\n  except OSError: pass\n"
            " for pid in children:\n  try: os.waitpid(pid,0)\n  except OSError: pass\n"
        )
        pids = _execute(workspace, runtime, pids_code, timeout=8)
        try:
            children_count = int(pids.get("stdout", "").strip().splitlines()[0])
        except (ValueError, IndexError):
            children_count = 100
        add("process-limit", pids.get("status") == "completed" and pids.get("child_exit_code") == 0 and
            1 <= children_count < docker_backend.PIDS_LIMIT and
            pids.get("isolation", {}).get("effective_container_config", {}).get("checks", {}).get("pids_limit") is True,
            {"result": pids, "spawned_children_before_denial": children_count})

        timeout_code = (
            "import subprocess,sys,time\n"
            "subprocess.Popen([sys.executable,'-I','-B','-c','import time; time.sleep(60)'],"
            "start_new_session=True)\n"
            "time.sleep(60)\n"
        )
        timed = _execute(workspace, runtime, timeout_code, timeout=1)
        cleanup_ok = timed.get("isolation", {}).get("container_cleanup", {}).get("confirmed") is True
        container_name = timed.get("isolation", {}).get("container_name")
        absent = not container_name or subprocess.run([docker_backend._docker(), "inspect", container_name],
                                                       capture_output=True).returncode != 0
        add("timeout-background-cleanup", timed.get("status") == "timeout" and cleanup_ok and absent, timed)

        normal_background_code = (
            "import subprocess,sys\n"
            "subprocess.Popen([sys.executable,'-I','-B','-c','import time; time.sleep(60)'],"
            "start_new_session=True)\n"
        )
        normal_background = _execute(workspace, runtime, normal_background_code, timeout=5)
        normal_name = normal_background.get("isolation", {}).get("container_name")
        normal_absent = not normal_name or subprocess.run([docker_backend._docker(), "inspect", normal_name],
                                                           capture_output=True).returncode != 0
        add("normal-exit-background-cleanup", normal_background.get("status") == "completed" and
            normal_background.get("child_exit_code") == 0 and normal_absent and
            normal_background.get("isolation", {}).get("container_cleanup", {}).get("confirmed") is True,
            normal_background)

    report["status"] = "passed" if report["checks"] and all(c["status"] == "passed" for c in report["checks"]) else "failed"
    return report


class PortableDockerExecutionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_real_unavailable_daemon_blocks_without_fallback(self):
        result = _unavailable_daemon_check()
        self.assertTrue(result["passed"], json.dumps(result, indent=2))

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI unavailable")
    def test_remote_docker_endpoints_are_rejected_before_cli_use(self):
        for endpoint in ("tcp://example.invalid:2376", "ssh://user@example.invalid"):
            with self.subTest(endpoint=endpoint), patch.dict(os.environ, {"DOCKER_HOST": endpoint}):
                os.environ.pop("DOCKER_CONTEXT", None)
                self.assertEqual(docker_backend._endpoint_identity()["endpoint_type"], "unsupported-remote")
                status = docker_backend.backend_status()
                self.assertFalse(status["ready"])
                self.assertEqual(status["reason"], "Docker endpoint must resolve to a local Unix socket")
                with patch.object(docker_backend, "_run") as docker_run:
                    self.assertEqual(docker_backend.prepare_image()["pull_status"], "blocked")
                    docker_run.assert_not_called()

    def test_unavailable_backend_blocks_without_running_host_canary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace, runtime = root / "workspace", root / "runtime"
            workspace.mkdir()
            runtime.mkdir()
            marker = root / "host-canary.txt"
            marker.write_text("unchanged")
            code = "open(%r,'w').write('executed')" % str(marker)
            with patch("docker_backend.backend_status", return_value={"ready": False, "reason": "test disconnect", "image_ref": docker_backend.IMAGE_REF}):
                result = _execute(workspace, runtime, code)
            self.assertEqual(result["status"], "blocked", result)
            self.assertIsNone(result["child_exit_code"])
            self.assertEqual(marker.read_text(), "unchanged")

    def test_docker_mode_never_falls_back_when_create_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace, runtime = root / "workspace", root / "runtime"
            workspace.mkdir()
            runtime.mkdir()
            marker = root / "host-canary.txt"
            marker.write_text("unchanged")
            code = "open(%r,'w').write('executed')" % str(marker)
            with patch("docker_backend.backend_status", return_value={"ready": True, "docker_cli": "/usr/bin/docker", "image_ref": docker_backend.IMAGE_REF}), \
                 patch("docker_backend._run", return_value=subprocess.CompletedProcess([], 1, b"", b"owned create failure")):
                result = _execute(workspace, runtime, code)
            self.assertEqual(result["status"], "blocked", result)
            self.assertIsNone(result["child_exit_code"])
            self.assertEqual(result["isolation"]["reason"], "owned create failure")
            self.assertEqual(marker.read_text(), "unchanged")

    def test_real_docker_boundaries_and_resource_limits(self):
        report = run_boundary_checks()
        if report["status"] == "blocked":
            self.skipTest(report.get("reason", "Docker unavailable"))
        self.assertEqual(report["status"], "passed", json.dumps(report, indent=2))


if __name__ == "__main__":
    unittest.main()
