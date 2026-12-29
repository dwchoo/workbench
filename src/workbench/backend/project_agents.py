"""Private project selections. User presets supply capabilities and contain no credentials."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
import re
from typing import Mapping, Any

from .paths import DataDirError, ensure_private_dir, write_private_json

FIELDS = ("manager_engine", "manager_model", "manager_profile", "worker_profile", "worker_model")
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}")
FILE_NAME = "agent-runtime.json"


def _validated(value: Mapping[str, Any]) -> dict:
    if value.keys() - set(FIELDS):
        raise DataDirError("Unknown project agent selection.")
    selected = {field: value.get(field) for field in FIELDS}
    if selected["manager_engine"] is None:
        selected["manager_engine"] = "omp"
    if selected["manager_engine"] not in ("omp", "pi"):
        raise DataDirError("Manager engine must be pi or omp.")
    for field in ("manager_profile", "worker_profile"):
        name = selected[field]
        if name is not None and (not isinstance(name, str) or not PROFILE_NAME.fullmatch(name)):
            raise DataDirError("Invalid project agent profile name.")
    from .pi_runtime import validate_model
    from .launcher import StartRequirementError
    for field in ("manager_model", "worker_model"):
        try:
            validate_model(selected[field])
        except StartRequirementError as exc:
            raise DataDirError(str(exc)) from exc
    return selected


def load_selection(data_root: Path, overrides: Mapping[str, Any] | None = None) -> dict:
    path = Path(data_root) / FILE_NAME
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        stored = {"schema_version": 1}
    except OSError as exc:
        raise DataDirError("Cannot open project agent selection.") from exc
    else:
        try:
            with os.fdopen(descriptor, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 16384):
                    raise DataDirError("Project agent selection must be a private regular JSON file.")
                stored = json.loads(stream.read(16385))
        except (ValueError, OSError) as exc:
            raise DataDirError("Cannot read project agent selection JSON.") from exc
    if (not isinstance(stored, dict) or type(stored.get("schema_version")) is not int
            or stored.get("schema_version") != 1):
        raise DataDirError("Unsupported project agent selection.")
    selected = _validated({key: value for key, value in stored.items() if key != "schema_version"})
    updates = {key: value for key, value in (overrides or {}).items() if value is not None}
    if updates.get("manager_engine", selected["manager_engine"]) != selected["manager_engine"]:
        selected.update(manager_model=None, manager_profile=None)
    if "manager_profile" in updates:
        selected["manager_model"] = None
    if "worker_profile" in updates:
        selected["worker_model"] = None
    return _validated({**selected, **updates})


def save_selection(data_root: Path, selection: Mapping[str, Any]) -> None:
    selected = _validated(selection)
    ensure_private_dir(Path(data_root))
    write_private_json(Path(data_root) / FILE_NAME, {"schema_version": 1, **selected})
