"""Explicit Board Pi launch; user configuration is never imported."""
from __future__ import annotations

from pathlib import Path
import json
import os
import tempfile
import stat
from types import SimpleNamespace

from workbench.backend import launcher, pi_runtime
from workbench.backend.paths import DataDirError, write_private_bytes
from ..process import hub_environment
from . import launch

TOOLS = ('read', 'ls', 'grep', 'find', 'bash', 'edit', 'write')
PROBE = b'''import { writeSync } from "node:fs";
export default function(pi) {
  pi.on("session_start", (_event, ctx) => {
    const prompt = ctx.getSystemPrompt();
    const contextFiles = typeof prompt === "string" ? (prompt.match(/<project_instructions\\s+path=/g) ?? []) : null;
    writeSync(1, JSON.stringify({type:"workbench_pi_isolation", contextFiles, tools:pi.getActiveTools().slice().sort()})+"\\n");
  });
}
'''


def clean_environment(base):
    return {key: value for key, value in pi_runtime.without_loaders(hub_environment(base)).items()
            if key not in (launch.KEY_ENV, launch.URL_ENV, 'NODE_OPTIONS', 'NODE_PATH')
            and not key.startswith(('PI_', 'OMP_', 'WORKBENCH_G3_', 'WORKBENCH_PI_', 'WORKBENCH_USER_', 'XDG_'))}


def verify_configuration(home):
    pi_runtime.verify_home(home)
    # An auth helper can resolve !shell or an environment name after the
    # preflight. It must never inherit or resolve the per-agent Hub key.
    auth = home.agent_dir / 'auth.json'
    if auth.exists():
        try:
            accounts = json.loads(auth.read_bytes())
        except ValueError:
            raise DataDirError('Invalid Pi auth store. Run pi auth login outside Workbench.') from None
        if not isinstance(accounts, dict):
            raise DataDirError('Invalid Pi auth store.')
        for entry in accounts.values():
            if isinstance(entry, dict) and entry.get('type') == 'api_key':
                key = entry.get('key')
                if (not isinstance(key, str) or key.strip().startswith('!') or '$' in key
                        or key.strip() in (launch.KEY_ENV, launch.URL_ENV)):
                    raise DataDirError('Board Pi cannot use dynamic credential helpers. Use pi auth login.')
    # Pi writes this derived model catalog during auth/RPC startup. Never reuse it
    # in a process carrying the Hub key: regenerate from Pi's built-in catalog.
    for name in ('models-store.json', 'settings.json'):
        cache = home.agent_dir / name
        if os.path.lexists(cache):
            info = cache.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise DataDirError('Board Pi cache must be a plain owned file.')
            cache.unlink()
    # Even disabled user files can contain provider header/environment interpolation.
    # The owned home may hold only Pi's auth link; sessions live outside the agent directory.
    if any(path.name != 'auth.json' for path in home.agent_dir.iterdir()):
        raise DataDirError('Board Pi configuration contains unmanaged files. Remove them from the owned agent directory.')


def environment(base, home):
    env = clean_environment(base)
    env.update(HOME=str(home.root), PI_CODING_AGENT_DIR=str(home.agent_dir),
               PI_CODING_AGENT_SESSION_DIR=str(home.session_dir), WORKBENCH_AGENT_ENGINE='pi',
               TERM=launch.DISPLAY_TERM, COLORTERM='truecolor')
    return launch.utf8_locale(env)


def prepare_files(agent, base):
    home = pi_runtime.prepare_home(agent.home, base, role='board')
    verify_configuration(home)
    launch.install_board_skill(agent.home)
    return home


async def prepare(owner, agent):
    try:
        pi, version = await owner._blocking(pi_runtime.resolve_pi, clean_environment(owner.environment),
                                            owner.environment.get('WORKBENCH_PI'))
        prompt = launch.role_prompt(owner.config)
        model = launch.board_model(owner.config)
        if agent.profile:
            from workbench.backend.agent_profiles import resolve_profile
            profile = resolve_profile(agent.profile, role='board', engine='pi', environment=owner.environment)
            if profile.skills != (launch.SKILL_NAME,):
                raise ValueError('Board profiles must use only wb-inbox')
            model = profile.model or model
            if profile.persona:
                prompt += '\n\n' + profile.persona
        pi_runtime.validate_model(model)
        home = await owner._blocking(prepare_files, agent, owner.environment)
        plan = SimpleNamespace(pi=pi, pi_version=version, worker_model=model)
        await owner._blocking(pi_runtime.check_auth, plan, home, clean_environment(owner.environment))
    except launcher.StartRequirementError as exc:
        raise launch.BoardLaunchError('pi_unavailable', str(exc), message=str(exc)) from exc
    except ValueError as exc:
        raise launch.BoardLaunchError('profile_invalid', str(exc), message=str(exc)) from exc
    except (DataDirError, OSError) as exc:
        raise launch.BoardLaunchError('pi_auth_unavailable', str(exc), message=str(exc)) from exc
    args = [pi, '--agent-dir', str(home.agent_dir), '--session-dir', str(home.session_dir),
            '--no-approve', '--no-extensions', '--no-mcp', '--no-context-files', '--no-skills',
            '--no-prompt-templates', '--no-themes', '--tools', ','.join(TOOLS),
            '--append-system-prompt', prompt, '--skill', str(agent.home / launch.SKILLS_DIR_NAME / launch.SKILL_NAME)]
    if model:
        args += ['--model', model]
    if any(home.session_dir.rglob('*.jsonl')):
        args += ['--continue']
    issued = await owner._blocking(owner._rotate, agent.id)
    try:
        if owner.listener is None:
            owner.listener = owner._listener_source()
        url = await owner.listener.start()
        verify_configuration(home)
    except (RuntimeError, OSError, DataDirError) as exc:
        await owner._blocking(owner.drop_key, agent.id, issued.key_id)
        raise launch.BoardLaunchError('internal_listener_failed', str(exc)) from exc
    env = environment(owner.environment, home)
    env.update({launch.KEY_ENV: issued.raw, launch.URL_ENV: url, launch.BOARD_TERMINAL_ENV: '1'})
    env.update({key: launch._with_loopback(env.get(key)) for key in launch.NO_PROXY_ENV})
    return launch.AgentLaunch(args, env, str(launch.omp_home.environment_home(owner.environment)), issued.key_id, float(owner.clock()), Path(agent.home), 'pi')


def check(owner, started, cancel):
    try:
        # The live PTY owns its settings, derived catalog and session files.
        with tempfile.TemporaryDirectory(dir=started.home, prefix='audit-') as directory:
            home = pi_runtime.prepare_home(Path(directory), owner.environment, role='board')
            verify_configuration(home)
            probe = home.root / 'board-audit.ts'
            write_private_bytes(probe, PROBE)
            command = [arg for arg in started.argv if arg != '--continue']
            for option, path in (('--agent-dir', home.agent_dir), ('--session-dir', home.session_dir)):
                command[command.index(option) + 1] = str(path)
            command.extend(['--offline', '--extension', str(probe)])
            result = pi_runtime.check_isolation(command, cwd=started.cwd,
                                                environment=environment(owner.environment, home), role='board',
                                                allowed_skills=(launch.SKILL_NAME,), timeout=owner.check_timeout, cancel=cancel)
        verdict = launch.isolation_failure(result)
        observed = result.get('observed') or {}
        if verdict is None and set(observed.get('tools', ())) != set(TOOLS):
            verdict = 'leak:board_tools'
        owner.record_event({'event': 'start', 'engine': 'pi', 'resume': '--continue' in started.argv,
                            'isolation': verdict or 'ok'}, started.home)
        return verdict
    except (DataDirError, OSError) as exc:
        return f'check_failed:{exc}'[:launch.REASON_LIMIT]
