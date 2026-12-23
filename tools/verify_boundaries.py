#!/usr/bin/env python3
"""Run real Docker boundary checks and preserve a hashed external receipt."""
from __future__ import annotations

from datetime import datetime, timezone
import argparse
import hashlib
import json
from pathlib import Path
import sys
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))
from test_portable_execution import run_boundary_checks  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path,
                        help="external directory for the timestamped JSON receipt and SHA-256 file")
    args = parser.parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = run_boundary_checks()
    report["recorded_at_utc"] = datetime.now(timezone.utc).isoformat()
    report["command"] = ["python3", *sys.argv[1:]]
    report["source_sha256"] = {
        relative: hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()
        for relative in ("runner/execution.py", "runner/docker_backend.py",
                         "runner/grader_child.py", "runner/test_portable_execution.py",
                         "tools/verify_boundaries.py")
    }
    destination = args.output.expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    report_path = destination / ("docker-boundaries-" + stamp + "-" + uuid.uuid4().hex[:8] + ".json")
    encoded = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    with report_path.open("xb") as handle:
        handle.write(encoded)
    digest = hashlib.sha256(encoded).hexdigest()
    digest_path = destination / (report_path.stem + ".sha256")
    with digest_path.open("x", encoding="utf-8") as handle:
        handle.write(digest + "  " + report_path.name + "\n")
    summary = {
        "status": report["status"],
        "checks": {check["name"]: check["status"] for check in report["checks"]},
        "report": str(report_path),
        "sha256": digest,
    }
    print(json.dumps(summary, sort_keys=True, indent=2))
    return 0 if report["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
