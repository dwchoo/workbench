"""A single inline SSH login; commands never use the local or remote PTY."""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4


_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_LIMIT = 65536
_MANUAL_LIMIT = 16384

# The shell stays in this function before showing the native editor. Only the
# relay can release it to manual input or deliver a command. PTY output is not
# part of the protocol. As with the interactive terminal, the same UID and its
# shell startup code are trusted, not isolated from arbitrary user commands.
_PROMPT = r'''
__wb_inline_eval() {
    typeset __wb_op= __wb_id= __wb_data= __wb_code= __wb_rc= __wb_one
    for __wb_one in once; do
        if builtin eval "$1"; then return 0; else return "$?"; fi
    done
    return 2
}
__wb_inline_manual_begin() {
    typeset __wb_reply
    builtin printf 'MANUAL_BEGIN\n' >&6 || return
    IFS= builtin read -r __wb_reply <&6 && [ "$__wb_reply" = MANUAL_ACK ]
}
__wb_inline_prompt() {
    typeset __wb_op __wb_id __wb_data __wb_code __wb_rc
    while :; do
        builtin printf 'READY\n' >&6 || return
        IFS= builtin read -r __wb_op <&6 && [ "$__wb_op" = READY_ACK ] || return
        # Emit the standby prompt only after the relay finishes the prior output.
        builtin printf '%s:%s$ ' "${HOSTNAME:-${HOST:-ssh}}" "$PWD"
        if ! IFS=' ' builtin read -r __wb_op __wb_id __wb_data <&6; then return; fi
        builtin printf '\r\033[K'
        case "$__wb_op" in
            USER) return ;;
            RUN) ;;
            *) return 1 ;;
        esac
        builtin printf -v __wb_code '%b' "$__wb_data" || return
        builtin printf 'START %s\n' "$__wb_id" >&6 || return
        if __wb_inline_eval "$__wb_code" </dev/null 6>&-; then __wb_rc=0; else __wb_rc=$?; fi
        builtin printf 'DONE %s %s\n' "$__wb_id" "$__wb_rc" >&6 || return
    done
}
'''

_REMOTE = r'''
import base64, errno, fcntl, json, os, pathlib, pty, re, select, shlex, signal, socket, sys, termios, tty
from contextlib import ExitStack
root, session = sys.argv[1:]
shell = os.environ.get('SHELL', '')
kind = os.path.basename(shell)
if kind not in ('bash', 'zsh') or not os.path.isabs(shell):
    raise SystemExit('Workbench: inline SSH requires Bash or zsh.')

def line(obj):
    return (json.dumps(obj, separators=(',', ':')) + '\n').encode()

def stop(*_):
    raise SystemExit(129)

# Track manual typeahead across SSH reads. Known line-editor keys do not make
# an otherwise clean single submission uncertain. Incomplete/unknown escapes,
# multi-line pastes and any input after the submit still hold automation.
class ManualInput:
    paste_start = b'\x1b[200~'
    paste_end = b'\x1b[201~'
    edit_keys = tuple(b'\x1b' + seq for seq in (
        b'[A', b'[B', b'[C', b'[D', b'[H', b'[F', b'OA', b'OB', b'OC', b'OD',
        b'OH', b'OF', b'[1~', b'[3~', b'[4~', b'[7~', b'[8~'))

    def __init__(self):
        self.submitted = self.entered = 0
        self.tail = self.uncertain = self.pasting = False
        self.escape = b''

    def feed(self, data):
        for byte in data:
            if self.escape or byte == 27:
                self.tail = True
                self.escape += bytes((byte,))
                allowed = (self.paste_end,) if self.pasting else (*self.edit_keys, self.paste_start)
                if self.escape in allowed:
                    if self.escape == self.paste_start:
                        self.pasting = True
                    elif self.escape == self.paste_end:
                        self.pasting = False
                    self.escape = b''
                elif not any(key.startswith(self.escape) for key in allowed):
                    self.uncertain = True
                    self.escape = b''
            elif self.pasting:
                self.tail = True
                self.uncertain |= byte < 32 or byte == 127
            elif byte in (3, 10, 13):
                self.submitted += 1
                self.entered += byte in (10, 13)
                self.tail = False
            else:
                self.tail = True
                self.uncertain |= byte < 32 and byte != 8

    def clean(self):
        return not (self.tail or self.uncertain or self.pasting or self.escape) and self.submitted <= 1

with ExitStack() as resources:
    os.umask(0o077)
    os.mkdir(root, 0o700)
    directory = pathlib.Path(root)
    def cleanup():
        for p in directory.iterdir():
            p.unlink()
        directory.rmdir()
    resources.callback(cleanup)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGTERM, stop)
    env = os.environ.copy()
    home = pathlib.Path(env['HOME'])
    def source(path):
        name = shlex.quote(str(path))
        return '[ ! -r ' + name + ' ] || . ' + name + '\n'
    if kind == 'bash':
        # Match the normal interactive login files; the startup wrapper is
        # temporary, so bash's login_shell shopt itself is not set.
        profile = next((home / n for n in ('.bash_profile', '.bash_login', '.profile') if (home / n).is_file()), None)
        (directory / 'bashrc').write_text(source('/etc/profile') + (source(profile) if profile else '') + PROMPT
            + "\nPS0='$( __wb_inline_manual_begin )'\"${PS0-}\"\nPROMPT_COMMAND+=(__wb_inline_prompt)\n")
        argv = [shell, '--rcfile', root + '/bashrc', '-i']
    else:
        zdot = pathlib.Path(env.get('ZDOTDIR', str(home)))
        restore = ('export ZDOTDIR=' + shlex.quote(str(zdot)) if 'ZDOTDIR' in env else 'unset ZDOTDIR') + '\n'
        for name in ('.zshenv', '.zprofile', '.zshrc', '.zlogin', '.zlogout'):
            if name == '.zlogout':
                continue
            text = restore + source(zdot / name)
            if name == '.zlogin':
                text += PROMPT + ('\nprecmd_functions+=(__wb_inline_prompt)\n'
                                  'preexec_functions+=(__wb_inline_manual_begin)\n')
            else:
                text += 'export ZDOTDIR=' + shlex.quote(root) + '\n'
            (directory / name).write_text(text)
        env['ZDOTDIR'] = root
        argv = [shell, '-il']
    listener = resources.enter_context(socket.socket(socket.AF_UNIX))
    listener.bind(root + '/c')
    listener.listen(1)
    os.write(1, LISTENER_MARKER)
    control, child_control = socket.socketpair()
    resources.callback(control.close)
    resources.callback(child_control.close)
    terminal_mode = termios.tcgetattr(0)
    initial_size = fcntl.ioctl(0, termios.TIOCGWINSZ, b'\0' * 8)
    pid, master = pty.fork()
    if not pid:
        try:
            listener.close()
            control.close()
            fd = child_control.detach()
            if fd != 6:
                os.dup2(fd, 6)
                os.close(fd)
            os.set_inheritable(6, True)
            termios.tcsetattr(0, termios.TCSANOW, terminal_mode)
            fcntl.ioctl(0, termios.TIOCSWINSZ, initial_size)
            os.execve(shell, argv, env)
        finally:
            os._exit(127)
    child_control.close()
    def reap():
        try:
            os.killpg(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        os.close(master)
        for _ in range(20):
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
            select.select([], [], [], .01)
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)
    resources.callback(reap)
    tty.setraw(0)
    resources.callback(termios.tcsetattr, 0, termios.TCSANOW, terminal_mode)
    peer = None
    buffers = {control: bytearray()}
    current = None
    pending_status = None
    phase = 'manual'
    idle = False
    manual = ManualInput()
    captured = None
    manual_began = False
    seen = set()
    size = initial_size
    def publish(op, **fields):
        global peer
        if peer is not None:
            try:
                peer.sendall(line(dict(op=op, session_id=session, **fields)))
            except OSError:
                buffers.pop(peer, None)
                peer.close()
                peer = None
    def frames(s):
        chunk = s.recv(65536)
        buffer = buffers[s]
        if not chunk:
            raise EOFError
        buffer.extend(chunk)
        while (i := buffer.find(b'\n')) >= 0:
            if i < 1 or i >= 65536:
                raise ValueError
            packet = bytes(buffer[:i])
            del buffer[:i+1]
            yield packet
        if len(buffer) >= 65536:
            raise ValueError
    def forward_output(capture):
        try:
            data = os.read(master, 65536)
        except OSError as exc:
            if exc.errno == errno.EIO:
                raise EOFError from exc
            raise
        if not data:
            raise EOFError
        if capture is not None:
            capture.extend(data)
            del capture[:-16384]
        view = memoryview(data)
        while view:
            view = view[os.write(1, view):]

    def drain_output(capture):
        for _ in range(16):
            if not select.select([master], [], [], 0)[0]:
                return True
            forward_output(capture)
        return not select.select([master], [], [], 0)[0]

    while True:
        new_size = fcntl.ioctl(0, termios.TIOCGWINSZ, b'\0' * 8)
        if new_size != size:
            fcntl.ioctl(master, termios.TIOCSWINSZ, new_size)
            size = new_size
        inputs = [0, master, control, listener] + ([peer] if peer is not None else [])
        ready = select.select(inputs, [], [], .2)[0]
        if 0 in ready:
            # Input after submission might be a password or another command.
            # Publish only at READY, so even earlier output can be withheld.
            captured = None
        if control in ready:
            try:
                for packet in frames(control):
                    fields = packet.decode('ascii').split(' ')
                    if fields == ['READY']:
                        if drain_output(captured) and captured and 0 not in ready:
                            publish('manual_output', data_b64=base64.b64encode(captured).decode('ascii'))
                        captured, manual_began = None, False
                        idle = True
                        phase = 'ready' if manual.clean() else 'manual'
                        if current is not None:
                            if pending_status is None:
                                raise ValueError
                            publish('done', id=current, status=pending_status, state=phase)
                            current, pending_status = None, None
                        else:
                            publish('state', state=phase)
                        control.sendall(b'READY_ACK\n')
                    elif fields == ['MANUAL_BEGIN']:
                        drained = drain_output(None)
                        if (current is None and not idle and not manual_began and 0 not in ready
                                and manual.entered == 1 and manual.clean() and drained):
                            captured = bytearray()
                        else:
                            captured = None
                        manual_began = True
                        control.sendall(b'MANUAL_ACK\n')
                    elif fields == ['START', current] and phase == 'running':
                        publish('started', id=current)
                    elif len(fields) == 3 and fields[:2] == ['DONE', current] and phase == 'running':
                        pending_status = int(fields[2])
                        if not 0 <= pending_status <= 255:
                            raise ValueError
                    else:
                        raise ValueError
            except (EOFError, ValueError, OSError):
                break
        if select.select([master], [], [], 0)[0]:
            try:
                forward_output(captured)
            except EOFError:
                break
        # User input wins when it and a request are queued together.
        if 0 in ready:
            data = os.read(0, 4096)
            if not data:
                break
            if current is None:
                if idle:
                    control.sendall(b'USER\n')
                    idle = False
                    manual = ManualInput()
                    phase = 'manual'
                    publish('state', state=phase)
                manual.feed(data)
                while data:
                    data = data[os.write(master, data):]
        if listener in ready:
            accepted, _ = listener.accept()
            if peer is not None:
                accepted.close()
            else:
                peer = accepted
                resources.callback(accepted.close)
                buffers[accepted] = bytearray()
                publish('state', state=phase if current is None else 'unknown')
        sock = peer
        if sock is not None and sock in ready:
            try:
                for packet in frames(sock):
                    req = json.loads(packet)
                    ident, command = req['id'], req['command']
                    if (req.get('session_id') != session or req.get('op') != 'run'
                            or not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', ident)
                            or ident in seen or len(seen) >= 4096 or not isinstance(command, str)
                            or not command.strip() or '\0' in command or len(command.encode()) > 8192):
                        raise ValueError
                    seen.add(ident)
                    if not idle or phase != 'ready' or current is not None or os.tcgetpgrp(master) != pid:
                        publish('busy', id=ident, state='manual')
                        continue
                    encoded = ''.join('\\x%02x' % b for b in command.encode())
                    phase, idle, current = 'running', False, ident
                    control.sendall(('RUN ' + ident + ' ' + encoded + '\n').encode())
            except (EOFError, ValueError, KeyError, TypeError, OSError):
                buffers.pop(sock, None)
                sock.close()
                peer = None
'''


def shell_init(root: Path) -> str:
    command = shlex.join([sys.executable, "-I", __file__, str(root)])
    return ("\nssh() {\n"
            '    if [ "$#" -eq 1 ] && [ -t 0 ] && [ -t 1 ] && [ -t 2 ]; then\n'
            '        case "$1" in\n'
            '            ""|[!a-zA-Z0-9]*|*[!a-zA-Z0-9._-]*) ;;\n'
            f'            *) command {command} "$1" 7<&- 8<&- 9>&-; return $? ;;\n'
            '        esac\n'
            '    fi\n'
            '    command ssh "$@"\n'
            '}\n')


def _birth(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]


def _listener_marker(session: str) -> bytes:
    return b"\x1b]777;Workbench-SSH-LISTENING;" + session.encode("ascii") + b"\x07"


def _forward_login(argv: list[str], marker: bytes, ready: Path) -> int:
    # Read only stdout to strip the exact session marker. OpenSSH still owns
    # the user TTY and stderr (authentication and connection errors).
    with subprocess.Popen(argv, stdout=subprocess.PIPE, bufsize=0) as ssh:
        assert ssh.stdout is not None
        pending = b""
        announced = False
        try:
            while data := os.read(ssh.stdout.fileno(), 65536):
                if not announced:
                    combined = pending + data
                    before, found, after = combined.partition(marker)
                    if found:
                        fd = os.open(ready, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        os.close(fd)
                        announced, pending, data = True, b"", before + after
                    else:
                        length = min(len(combined), len(marker) - 1)
                        while length and not combined.endswith(marker[:length]):
                            length -= 1
                        pending = combined[-length:] if length else b""
                        data = combined[:len(combined) - length]
                view = memoryview(data)
                while view:
                    view = view[os.write(1, view):]
            return ssh.wait()
        finally:
            if ssh.poll() is None:
                ssh.terminate()
                try:
                    ssh.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    ssh.kill()
                    ssh.wait()


def _login(root: Path, destination: str) -> int:
    if not _ALIAS.fullmatch(destination) or os.tcgetpgrp(0) != os.getpgrp():
        os.execvp("ssh", ["ssh", destination])
    session = str(uuid4())
    local = root / (session[:20] + ".sock")
    remote = "/tmp/wb-inline-" + uuid4().hex
    record = root / "inline-active.json"
    staging = root / (session + ".json")
    ready = root / (session + ".listening")
    marker = _listener_marker(session)
    remote_code = f"PROMPT={_PROMPT!r}\nLISTENER_MARKER={marker!r}\n" + _REMOTE
    remote_cmd = shlex.join(["/usr/bin/python3", "-I", "-u", "-c", remote_code, remote, session])
    info = {"destination": destination, "session_id": session, "pid": os.getpid(), "birth": _birth(os.getpid())}
    try:
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(info, stream)
        staging.replace(record)
        return _forward_login(["ssh", "-tt", "-e", "none", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                               "-o", "PermitLocalCommand=no", "-o", "ForkAfterAuthentication=no",
                               "-L", f"{local}:{remote}/c", "--", destination, remote_cmd], marker, ready)
    finally:
        if record.exists():
            try:
                if json.loads(record.read_text()).get("session_id") == session:
                    record.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass
        staging.unlink(missing_ok=True)
        local.unlink(missing_ok=True)
        ready.unlink(missing_ok=True)


class InlineSsh:
    def __init__(self, root: Path, info: dict):
        self.destination: str = info["destination"]
        self.session_id: str = info["session_id"]
        self.state = "connecting"
        self.command_id: str | None = None
        self.exit_code: int | None = None
        self._path = root / (self.session_id[:20] + ".sock")
        self._listener_ready = root / (self.session_id + ".listening")
        self._sock: socket.socket | None = None
        self._in = bytearray()
        self._out = bytearray()
        self._manual_output = bytearray()
        self._started = False
        self._seen: set[str] = set()

    def take_manual_output(self) -> bytes:
        """Consume bounded output from complete, safely separated manual commands."""
        output = bytes(self._manual_output)
        self._manual_output.clear()
        return output

    def submit(self, command_id: str, command: str) -> None:
        if self.state != "ready" or self._sock is None or self._out:
            raise RuntimeError("inline SSH receiver is not ready")
        if (not isinstance(command_id, str) or not _ID.fullmatch(command_id) or command_id in self._seen
                or len(self._seen) >= 4096 or not isinstance(command, str) or not command.strip()
                or "\0" in command or len(command.encode()) > 8192):
            raise ValueError("invalid or repeated inline SSH command")
        self._seen.add(command_id)
        self.command_id, self.exit_code, self.state = command_id, None, "running"
        self._started = False
        self._out.extend((json.dumps({"op": "run", "id": command_id, "command": command,
                                      "session_id": self.session_id}) + "\n").encode())

    def poll(self) -> None:
        if self.state in ("closed", "unknown"):
            return
        if self._sock is None:
            # A local -L socket can exist before the remote listener. The
            # marker permits one connect attempt, never an execution.
            if not self._listener_ready.is_file():
                return
            with_socket = socket.socket(socket.AF_UNIX)
            try:
                with_socket.setblocking(False)
                connected = with_socket.connect_ex(str(self._path)) == 0
            except OSError:
                connected = False
            if not connected:
                with_socket.close()
                self.close(unknown=True)
                return
            self._sock = with_socket
        try:
            if self._out:
                sent = self._sock.send(self._out)
                if not sent:
                    raise EOFError
                del self._out[:sent]
            data = self._sock.recv(_LIMIT)
            if not data:
                raise EOFError
            self._in.extend(data)
            while (end := self._in.find(b"\n")) >= 0:
                if not 0 < end < _LIMIT:
                    raise ValueError
                packet = json.loads(bytes(self._in[:end]))
                del self._in[:end + 1]
                self._accept(packet)
            if len(self._in) >= _LIMIT:
                raise ValueError
        except BlockingIOError:
            pass
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            self.close(unknown=True)

    def _accept(self, packet: dict) -> None:
        if not isinstance(packet, dict) or packet.get("session_id") != self.session_id:
            raise ValueError
        phase = packet.get("state")
        op = packet.get("op")
        if op == "manual_output":
            encoded = packet.get("data_b64")
            if (self.state == "running" or not isinstance(encoded, str)
                    or len(encoded) > 4 * ((_MANUAL_LIMIT + 2) // 3)):
                raise ValueError
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError from exc
            if len(data) > _MANUAL_LIMIT:
                raise ValueError
            self._manual_output.extend(data)
            del self._manual_output[:-_MANUAL_LIMIT]
            return
        if op == "state" and phase in ("manual", "ready", "unknown"):
            # A manual-state notification may precede a rejected queued request.
            if self.state != "running":
                self.state = phase
            return
        if self.state != "running" or packet.get("id") != self.command_id:
            raise ValueError
        if op == "started" and not self._started:
            self._started = True
            return
        if op == "busy" and phase == "manual" and not self._started:
            self.state = "manual"
            return
        status = packet.get("status")
        if (op != "done" or not self._started or phase not in ("ready", "manual")
                or type(status) is not int or not 0 <= status <= 255):
            raise ValueError
        self.state, self.exit_code = phase, status

    def _disconnect(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._in.clear()
        self._out.clear()

    def close(self, *, unknown: bool = False) -> None:
        self._disconnect()
        self.state = "unknown" if unknown or self.state in ("running", "unknown") else "closed"


def live_info(root: Path, shell_pid: int, foreground: int | None) -> dict | None:
    if foreground is None or foreground == shell_pid:
        return None
    try:
        path = root / "inline-active.json"
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info_stat = os.fstat(stream.fileno())
            if not stat.S_ISREG(info_stat.st_mode) or info_stat.st_uid != os.getuid() or info_stat.st_size > 1024:
                return None
            info = json.loads(stream.read(1025))
        pid = info["pid"]
        if (type(pid) is int and pid > 0 and os.getsid(pid) == shell_pid and os.getpgid(pid) == foreground
                and _birth(pid) == info["birth"] and _ALIAS.fullmatch(info["destination"])
                and _ID.fullmatch(info["session_id"])):
            return info
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return None


if __name__ == "__main__":
    raise SystemExit(_login(Path(sys.argv[1]), sys.argv[2]))
