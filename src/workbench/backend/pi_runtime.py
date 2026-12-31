"""Owned Pi configuration and explicit role startup; credentials are linked without reading."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from workbench.backend.paths import DataDirError, ensure_private_dir
from workbench.backend.omp_home import auth_store_state


_HOST_LOADERS = frozenset({"NODE_OPTIONS", "NODE_PATH", "BUN_OPTIONS", "BUN_ENV", "BUN_CONFIG",
                           "LD_PRELOAD", "LD_AUDIT", "BASH_ENV", "ENV", "PYTHONSTARTUP", "PYTHONHOME"})


def without_loaders(base: Mapping[str, str]) -> dict[str, str]:
    """Run Pi, including its probes, without ambient preloads or inherited Workbench tokens."""
    return {key: value for key, value in base.items()
            if key not in _HOST_LOADERS and key != "WB_API_KEY" and not key.startswith("WORKBENCH_G3_")}


def pi_auth_state(path: Path):
    """Only metadata is inspected. Permissions are never changed on an existing login."""
    state = auth_store_state(path)
    if state.ok and path.lstat().st_mode & 0o077:
        raise DataDirError("Pi authentication must be private. Set auth.json permissions to 0600.")
    return state


def resolve_pi(environment: Mapping[str, str], selected: str | None = None) -> tuple[str, str]:
    from workbench.backend.launcher import StartRequirementError, omp_version
    candidate = selected or environment.get("WORKBENCH_PI") or shutil.which("pi", path=environment.get("PATH", os.defpath))
    if not candidate or not os.access(candidate, os.X_OK):
        raise StartRequirementError("Pi Worker requires an executable pi. Install Pi or pass --pi/WORKBENCH_PI. No backend was started.")
    try:
        version = omp_version(candidate, environment=without_loaders(environment))
    except StartRequirementError as exc:
        raise StartRequirementError(f"Pi Worker could not start: {exc}") from exc
    return os.path.abspath(candidate), version


def validate_model(model: str | None) -> None:
    from workbench.backend.launcher import StartRequirementError
    if model is None:
        return
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.@/-]+(?::(?:off|minimal|low|medium|high|xhigh|max))?", model):
        raise StartRequirementError("Pi worker model must be an explicit provider/model with a supported thinking level.")


@dataclass(frozen=True)
class PiHome:
    root: Path
    agent_dir: Path
    session_dir: Path
    auth_source: Path
    auth_identity: tuple[int, int] | None = None


def auth_source(environment: Mapping[str, str]) -> Path:
    home = Path(environment.get('HOME') or Path.home())
    explicit = environment.get('WORKBENCH_PI_AGENT_DIR')
    inherited = environment.get('PI_CODING_AGENT_DIR')
    if inherited and not os.path.lexists(Path(inherited) / 'auth.json') and os.path.lexists(Path(inherited) / 'agent.db'):
        inherited = None
    agent = Path(explicit or inherited or home / '.pi/agent')
    if not agent.is_absolute():
        raise DataDirError('Pi agent directory must be absolute.')
    return agent / 'auth.json'


def prepare_home(data_root: Path, environment: Mapping[str, str], *, role: str = 'worker') -> PiHome:
    if role not in ('worker', 'manager', 'board'):
        raise ValueError('invalid Pi role')
    source = auth_source(environment)
    source_state = pi_auth_state(source)
    if not source_state.ok and source_state.detail != 'missing':
        raise DataDirError(f'Pi authentication unavailable ({source_state.detail}).')
    for parent in source.parents:
        if parent.is_symlink():
            raise DataDirError('Pi authentication directory must not contain symlinks.')
    root = ensure_private_dir(Path(data_root) / f'pi-{role}')
    agent = ensure_private_dir(root / 'agent')
    sessions = ensure_private_dir(root / 'sessions')
    target = agent / 'auth.json'
    shared = source_state.ok
    if target.is_symlink():
        if target.readlink() != source:
            raise DataDirError('Pi auth link points to another account. Restore the selected account before restarting.')
        if not shared:
            target.unlink()
    elif target.exists():
        if shared or not pi_auth_state(target).ok:
            raise DataDirError('Pi managed auth path must be a link to the selected login.')
    elif shared:
        target.symlink_to(source)
    return PiHome(root, agent, sessions, source, source_state.identity)


WORKER_TOOLS = ('read', 'ls', 'grep', 'find', 'to_manager', 'terminal', 'workbench_records', 'workbench_logs')
MANAGER_TOOLS = ('read', 'ls', 'grep', 'find', 'bash', 'edit', 'write', 'to_worker', 'terminal',
                 'restart_worker', 'workbench_status', 'stop_survivor', 'stop_command',
                 'workbench_inbox', 'workbench_records', 'workbench_logs')
ROLE_TOOLS = {'manager': MANAGER_TOOLS, 'worker': WORKER_TOOLS}


def command(plan, home: PiHome, *, role: str = 'worker', prompt: str = '', skill: str | None = None, skills: tuple[str, ...] = ()) -> list[str]:
    from workbench.backend.launcher import default_bridge_extension
    selected = Path(plan.bridge_extension)
    extension = default_bridge_extension().with_name('bridge.ts') if selected == default_bridge_extension() or str(selected) == 'entry.ts' else selected
    tools = ROLE_TOOLS[role]
    args = [plan.pi, '--agent-dir', str(home.agent_dir), '--session-dir', str(home.session_dir),
            '--no-approve', '--no-extensions', '--no-mcp', '--no-context-files', '--no-skills',
            '--no-prompt-templates', '--no-themes', '--tools', ','.join(tools),
            '--append-system-prompt', prompt, '--extension', str(extension)]
    if skill is not None:
        args.extend(['--skill', skill])
    for path in skills:
        args.extend(['--skill', path])
    model = getattr(plan, "manager_model", None) if role == "manager" else plan.worker_model
    if model is not None:
        args.extend(['--model', model])
    return args


def environment(base: Mapping[str, str], home: PiHome, *, role: str, token: str,
                bridge_socket: Path, version: str) -> dict[str, str]:
    import sys
    # Pi owns its configuration variables. Host shell state remains outside this mapping.
    env = {key: value for key, value in without_loaders(base).items()
           if not key.startswith(('PI_', 'OMP_', 'WORKBENCH_G3_', 'WORKBENCH_PI_', 'WORKBENCH_USER_', 'XDG_'))}
    env.update(PI_CODING_AGENT_DIR=str(home.agent_dir), PI_CODING_AGENT_SESSION_DIR=str(home.session_dir),
               WORKBENCH_AGENT_ENGINE='pi', WORKBENCH_G3_ROLE=role, WORKBENCH_G3_TOKEN=token,
               WORKBENCH_G3_GENERATION='1', WORKBENCH_G3_BRIDGE_SOCKET=str(bridge_socket),
               WORKBENCH_G3_EXPECTED_OMP_VERSION=version, WORKBENCH_INSTALL_PYTHON=sys.executable,
               HOME=str(home.root), TERM='xterm-256color', COLORTERM='truecolor')
    return env


def role_prompts(role: str) -> tuple[str, ...]:
    from workbench.backend.launcher import ROLE_PROMPTS, RECORDS_PROMPT
    return (*ROLE_PROMPTS[role], RECORDS_PROMPT)


def check_isolation(command, *, cwd, environment, role, allowed_skills, omp_version=None,
                    timeout=20, cancel=None, keep_raw=False):
    """Inspect the explicitly loaded Pi extension and RPC state without a model prompt."""
    from workbench.backend import launcher
    from workbench.runtime.process_evidence import LinuxProcessProbe, ProcessRef
    started = time.monotonic()
    result = dict(role=role, state='failed', ok=False, leaks=[], error=None, warnings=[], observed=None,
                  extension_errors=[], omp_version=omp_version, duration=None, cleanup=None)
    observations = []
    with tempfile.TemporaryFile() as stderr:
        process = None
        ref = None
        try:
            env = dict(environment, WORKBENCH_PI_ISOLATION_PROBE='1')
            process = subprocess.Popen([*command, '--mode', 'rpc', '--no-session'], cwd=cwd, env=env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                       start_new_session=True, close_fds=True)
            ticks = LinuxProcessProbe.start_ticks(process.pid)
            ref = ProcessRef('pi-isolation-check', process.pid, ticks, 1) if ticks else None
            data = launcher._rpc_exchange(process, [('pi-state', 'get_state'), ('pi-commands', 'get_commands')],
                                          started + timeout, cancel, observations=observations)
            if len(observations) != 1 or not isinstance(observations[0].get('tools'), list):
                raise launcher._CheckFailed('Pi extension did not report its active tools')
            observed = observations[0]
            tools = observed['tools']
            allowed = set(ROLE_TOOLS.get(role, tools))
            leaks = [f'tool:{tool}' for tool in tools if not isinstance(tool, str) or tool not in allowed]
            native = {'read', 'ls', 'grep', 'find', 'bash', 'edit', 'write'}
            required = set(ROLE_TOOLS.get(role, ())) - native
            leaks.extend(f'missing_tool:{tool}' for tool in sorted(required - set(tools)))
            skills = [row.get('name', '').removeprefix('skill:') for row in data['pi-commands'].get('commands', [])
                      if row.get('source') == 'skill']
            leaks.extend(f'skill:{skill}' for skill in skills if skill not in allowed_skills)
            leaks.extend(f'missing_skill:{skill}' for skill in allowed_skills if skill not in skills)
            prompt = data['pi-state'].get('systemPrompt')
            if isinstance(prompt, str):
                files = launcher.ambient_prompt_files(cwd, environment)
                leaks.extend(launcher.prompt_file_leaks(prompt, files, no_title=True))
            context_files = observed.get('contextFiles')
            if not isinstance(context_files, list):
                leaks.append('context_unobserved')
            elif context_files:
                leaks.append('ambient_context')
            result.update(observed=dict(tools=tools, skills=skills, model='/'.join(str(data['pi-state'].get('model', {}).get(key, '')) for key in ('provider', 'id'))),
                          leaks=leaks, state='leak' if leaks else 'ok', ok=not leaks)
            if keep_raw:
                result['raw'] = data
        except (OSError, launcher._CheckFailed) as exc:
            result['error'] = str(exc)
        finally:
            if process is not None:
                result['cleanup'] = launcher._stop_group(process, ref, launcher.ISOLATION_STOP_GRACE)
            stderr.seek(0)
            errors = stderr.read(65536).decode('utf-8', 'replace')
            result['extension_errors'] = [line for line in errors.splitlines() if 'Failed to load extension' in line]
            if result['extension_errors']:
                result.update(ok=False, state='failed', error='Pi extension failed to load')
    result['duration'] = round(time.monotonic() - started, 3)
    return result


def check_auth(plan, home: PiHome, base: Mapping[str, str], *, role: str = 'worker', timeout: float = 10) -> None:
    """Ask Pi for selected-provider readiness without refreshing or printing credentials."""
    model = getattr(plan, "manager_model", None) if role == "manager" else plan.worker_model
    provider = (model or '').split('/', 1)[0]
    if not provider:
        raise DataDirError('Pi authentication provider is not selected.')
    verify_home(home)
    env = environment(base, home, role=role, token='auth-check',
                      bridge_socket=home.root / 'absent.sock', version=plan.pi_version or '')
    try:
        result = subprocess.run([plan.pi, '--agent-dir', str(home.agent_dir), 'auth', 'check',
                                 '--provider', provider, '--no-refresh'], cwd=home.root, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DataDirError('Pi authentication check unavailable. Run pi auth check outside Workbench.') from exc
    verify_home(home)
    if result.returncode != 0:
        raise DataDirError(f'Pi authentication for {provider} is not ready. Run pi auth login {provider} outside Workbench.')


def verify_home(home: PiHome) -> None:
    for path in (home.root, home.agent_dir, home.session_dir):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise DataDirError('Pi role directories must be private user-owned plain directories.')
    for parent in home.auth_source.parents:
        if parent.is_symlink():
            raise DataDirError('Pi authentication directory changed to a symlink.')
    source = pi_auth_state(home.auth_source)
    if home.auth_identity is not None and source.identity != home.auth_identity:
        raise DataDirError('Pi authentication changed before startup. Retry with the selected login.')
    target = home.agent_dir / 'auth.json'
    if source.ok and (not target.is_symlink() or target.readlink() != home.auth_source):
        raise DataDirError('Pi authentication link no longer matches the selected login.')
    if not source.ok and source.detail != 'missing':
        raise DataDirError('Pi authentication source is unsafe.')
    if not source.ok and os.path.lexists(target) and not pi_auth_state(target).ok:
        raise DataDirError('Pi managed authentication path is unsafe.')
