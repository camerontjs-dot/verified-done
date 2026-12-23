"""Explicit task-version selection. Baseline files never move or get rewritten."""
import json
from pathlib import Path


def task_directory(tasks_root, task_id, *, repo, selection="current"):
    root, repository = Path(tasks_root), Path(repo)
    if Path(task_id).name != task_id or task_id in ("", ".", ".."):
        raise ValueError("invalid task id")
    baseline = root / task_id
    expected_version = None
    # Disposable mutations/test fixtures have their own authority, with no
    # implicit lookup into the production repository.
    if root.resolve() != (repository / "tasks").resolve() or selection == "baseline":
        target = baseline
    elif selection == "current":
        manifest = repository / "task_versions" / "ACTIVE.json"
        if not manifest.exists():
            target = baseline
        else:
            data = json.loads(manifest.read_text())
            if data.get("schema_version") != 1 or task_id not in data.get("tasks", {}):
                raise ValueError("active task version is missing")
            entry = data["tasks"][task_id]
            version = entry.get("task_version")
            expected_version = version
            path = entry.get("path")
            valid = {f"tasks/{task_id}", f"task_versions/{task_id}/v{version}"}
            if type(version) is not int or version < 1 or path not in valid:
                raise ValueError("invalid active version binding")
            target = repository / path
    else:
        try:
            version = int(selection)
        except (ValueError, TypeError):
            raise ValueError("select current, baseline, or a positive integer version") from None
        if version < 1:
            raise ValueError("task version must be positive")
        original = json.loads((baseline / "task.json").read_text())
        target = baseline if original["task_version"] == version else repository / "task_versions" / task_id / f"v{version}"
    if target.is_symlink() or not (target / "task.json").is_file():
        raise ValueError("task version unavailable; no historical definition is inferred")
    metadata = json.loads((target / "task.json").read_text())
    if metadata.get("id") != task_id:
        raise ValueError("task id does not match selected version")
    if expected_version is not None and metadata.get("task_version") != expected_version:
        raise ValueError("active manifest version does not match task metadata")
    if selection not in ("current", "baseline") and metadata.get("task_version") != int(selection):
        raise ValueError("task version binding mismatch")
    return target
