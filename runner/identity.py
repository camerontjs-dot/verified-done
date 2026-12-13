"""Content identity for authored tasks. Historical absence stays unavailable."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def task_identity(task_dir: Path) -> dict:
    task_dir = Path(task_dir)
    metadata = json.loads((task_dir / "task.json").read_text())
    version = metadata.get("task_version")
    if type(version) is not int or version < 1:
        raise ValueError("task_version must be a positive integer")
    items = []
    for path in sorted(task_dir.rglob("*")):
        rel = path.relative_to(task_dir)
        if ("solution" in rel.parts or "negatives" in rel.parts or "__pycache__" in rel.parts
                or path.suffix == ".pyc" or rel.as_posix() == "RTM.md"):
            continue
        if path.is_symlink():
            raise ValueError("task identity refuses symlinks")
        if not path.is_file():
            continue
        data = path.read_bytes()
        if rel.as_posix() == "task.json":
            # Avoid a self-referential digest if an external author stamps it.
            body = dict(metadata)
            body.pop("task_sha256", None)
            data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        items.append([rel.as_posix(), digest_bytes(data)])
    return {
        "task_version": version,
        "task_sha256": digest_bytes(json.dumps(items, separators=(",", ":")).encode()),
        "verifier_sha256": digest_bytes((task_dir / "verify.py").read_bytes()),
        "task_identity_version": "task-input-v2",
    }


def assert_comparable(rows: list[dict]) -> None:
    """Pooling requires the same recorded task hash, never a path alias."""
    hashes = {r.get("task_sha256") for r in rows}
    if None in hashes or "unavailable" in hashes or len(hashes) != 1:
        raise ValueError("refuse pooling: task hashes differ or run-time task identity is unavailable")
