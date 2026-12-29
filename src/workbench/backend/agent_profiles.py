"""Trusted user presets. A project or Board entry can select a name, never a file or extra argv."""
from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass
from typing import Mapping

from workbench.hub.config import config_dir
from workbench.backend.launcher import role_skill_allowlist

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}")
_ROLES = {"board", "manager", "worker"}
_ENGINES = {"pi", "omp"}


@dataclass(frozen=True, slots=True)
class AgentProfile:
    model: str | None
    persona: str
    skills: tuple[str, ...]


def profile_skills(role: str) -> tuple[str, ...]:
    if role == "board":
        from workbench.hub.board.launch import SKILL_NAME
        return (SKILL_NAME,)
    return role_skill_allowlist(role)


def _profiles(environment: Mapping[str, str] | None) -> dict:
    path = config_dir(environment) / "profiles.toml"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError("Cannot open the Workbench profiles file.") from exc
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("Workbench profiles must be a user-owned, non-writable-by-others file.")
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("Workbench profiles exceed 64 KiB.")
    try:
        config = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Workbench profiles.toml cannot be parsed.") from exc
    rows = config.get("profiles", {})
    if not isinstance(rows, dict) or config.keys() - {"profiles"}:
        raise ValueError("Expected [profiles.name] tables.")
    return rows


def profile_names(*, role: str, engine: str, environment: Mapping[str, str] | None = None) -> list[str]:
    return sorted(name for name, item in _profiles(environment).items()
                  if _NAME.fullmatch(name) and isinstance(item, dict)
                  and item.get("role") == role and item.get("engine") == engine)


def resolve_profile(name: str | None, *, role: str, engine: str,
                    environment: Mapping[str, str] | None = None) -> AgentProfile:
    if role not in _ROLES or engine not in _ENGINES or (role == "worker" and engine != "pi"):
        raise ValueError("Unsupported Workbench role or engine.")
    skills = profile_skills(role)
    if name is None:
        return AgentProfile(None, "", skills)
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("Invalid Workbench profile name.")
    item = _profiles(environment).get(name)
    if not isinstance(item, dict) or item.get("role") != role or item.get("engine") != engine:
        raise ValueError(f"Unknown {engine} profile for {role}: {name}")
    if item.keys() - {"role", "engine", "model", "persona", "skills"}:
        raise ValueError("A profile only accepts role, engine, model, persona and skills.")
    model = item.get("model")
    if model is not None:
        from workbench.backend.launcher import StartRequirementError
        from workbench.backend.pi_runtime import validate_model
        try:
            validate_model(model)
        except StartRequirementError as exc:
            raise ValueError("Invalid profile model. Specify provider/model[:thinking].") from exc
    persona = item.get("persona", "")
    if (not isinstance(persona, str) or len(persona) > 4096 or persona.lstrip().startswith(("/", "@", "-"))
            or any(ord(char) < 32 and char not in "\n\t" for char in persona)):
        raise ValueError("A persona must contain only plain role instructions up to 4096 characters.")
    selected = item.get("skills", list(skills))
    if not isinstance(selected, list) or any(skill not in skills for skill in selected):
        raise ValueError(f"This profile requests a skill outside {role}'s permitted set.")
    required = skills[0] if role == "board" else {"manager": "to-worker", "worker": "to-manager"}[role]
    if required not in selected:
        raise ValueError(f"{role} requires the {required} skill.")
    return AgentProfile(model, persona, tuple(dict.fromkeys(selected)))
