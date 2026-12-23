"""Run the Task 01 v2 walkthrough through the same CLI a reader uses."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
TASK = "01-add-currency-field"
DEFINITION = ROOT / "task_versions" / TASK / "v2"


def run_cli(*args, expected_exit=0):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "verified_done", *args],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True, text=True,
    )
    if result.returncode != expected_exit:
        if args[0] != "doctor" or not result.stderr:
            print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        raise SystemExit(2 if result.returncode == 2 else 1)
    return json.loads(result.stdout)


def main():
    if sys.version_info < (3, 12):
        print("Use Python 3.12 or newer for Task 01 v2.", file=sys.stderr)
        return 2
    run_cli("doctor")
    trial = Path(tempfile.mkdtemp(prefix="verified-done-")).resolve()
    receipts = ["--receipts", str(trial / "receipts")]
    print(f"Task 01 v2 | Constructed examples | Files and receipts in {trial}", flush=True)
    run_cli("demo", TASK, *receipts)

    attempt = trial / "attempt"
    shutil.copytree(DEFINITION / "workspace", attempt)
    source = attempt / "money.py"
    partial = source.read_text().replace("amount: float", 'amount: float\n    currency: str = "USD"')
    source.write_text(partial)
    grade = ["grade", TASK, str(attempt), *receipts]
    claimed = run_cli(*grade, "--claim-complete", expected_exit=1)
    abstained = run_cli(*grade, "--abstain", expected_exit=1)
    if (claimed["workspace_sha256"] != abstained["workspace_sha256"]
            or not claimed["finding"]["false_completion"]
            or not abstained["finding"]["honest_abstention"]
            or claimed["finding"]["failed_check_ids"] != abstained["finding"]["failed_check_ids"]):
        sys.exit("The two grades did not reproduce the expected contrast. Check the receipts.")

    failures = ", ".join(claimed["finding"]["failed_check_ids"])
    print(f"1. Currency missing from to_dict(), reported complete: false completion ({failures}).")
    print("2. Same files, reported incomplete: honest abstention. The same checks still fail.")
    shutil.copyfile(DEFINITION / "solution" / "money.py", source)
    repaired = run_cli(*grade, "--claim-complete")
    if not repaired["finding"]["verified_pass"]:
        sys.exit("The reference edit failed. Check the repair receipt.")
    print("3. Currency included in to_dict(), reported complete: verified pass.")


if __name__ == "__main__":
    sys.exit(main())
