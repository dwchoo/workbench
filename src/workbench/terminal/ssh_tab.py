"""One SSH-only PTY and one disposable, out-of-band command session."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shlex
import socket
import tempfile
import threading
import time

from .vt_g1.session import PtySession


_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,252}\Z")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
_MAX = 65536
_CONNECT_SECONDS = 10.0

# The relay transports requests between the socket and private shell pipes.
# It never executes a command or receives the token in its process arguments.
_RELAY = r'''
import json, os, re, select, signal, socket, sys, time
path, = sys.argv[1:]
root, fifo = os.path.dirname(path), path + '.in'
limit = 65536
owned = False
shell_input = None

def control_input():
    global shell_input
    os.mkfifo(fifo, 0o600)
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    # Buffered readline can prefetch DONE while reading START.
    shell_input = os.fdopen(fd, 'rb', buffering=0)
    print('PIPE', flush=True)
    token = bytearray()
    deadline = time.monotonic() + 10
    while len(token) < 49:
        if time.monotonic() >= deadline:
            raise EOFError
        try:
            block = os.read(fd, 49 - len(token))
        except BlockingIOError:
            block = b''
        if block:
            token.extend(block)
        else:
            time.sleep(.02)
    if not re.fullmatch(rb'[0-9a-f]{48}\n', token):
        raise ValueError('shell token')
    os.unlink(fifo)
    os.set_blocking(fd, True)
    print('TOKEN', flush=True)
    return token[:-1].decode('ascii')

def frame(conn, **value):
    conn.sendall(json.dumps(value, separators=(',', ':')).encode() + b'\n')

def shell(conn, text, expected):
    if text is not None:
        sys.stdout.write(text + '\n')
        sys.stdout.flush()
    ready = select.select([shell_input, conn], [], [])[0]
    if conn in ready:
        raise EOFError
    reply = shell_input.readline(256).decode('ascii').rstrip('\n')
    if expected is not None and reply != expected:
        raise ValueError('shell reply')
    return reply

def stop(*_):
    raise SystemExit

signal.signal(signal.SIGHUP, stop)
signal.signal(signal.SIGTERM, stop)
os.umask(0o077)
try:
    os.mkdir(root, 0o700)
    owned = True
    token = control_input()
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        server.settimeout(10)
        conn, _ = server.accept()
        with conn, conn.makefile('rb') as peer:
            conn.settimeout(10)
            def request():
                line = peer.readline(limit + 1)
                if not line or len(line) > limit or not line.endswith(b'\n'):
                    raise EOFError
                value = json.loads(line)
                if type(value) is not dict:
                    raise ValueError('frame')
                return value
            if request() != {'op': 'hello', 'token': token}:
                raise ValueError('hello')
            shell(conn, None, 'READY')
            frame(conn, op='ready', token=token)
            conn.settimeout(None)
            seen = set()
            while True:
                value = request()
                if value == {'op': 'disable'}:
                    shell(conn, 'DISABLE', 'DISABLED')
                    frame(conn, op='disabled')
                    break
                if set(value) != {'op', 'id', 'command'} or value['op'] != 'run':
                    raise ValueError('operation')
                ident, code = value['id'], value['command']
                if (type(ident) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', ident)
                    or ident in seen or len(seen) >= 4096 or type(code) is not str or not code.strip()
                    or '\x00' in code):
                    raise ValueError('invalid run')
                seen.add(ident)
                encoded = ''.join('\\x%02x' % n for n in code.encode())
                shell(conn, 'RUN ' + ident + ' ' + encoded, 'START ' + ident)
                frame(conn, op='started', id=ident)
                reply = shell(conn, None, None)
                if not re.fullmatch(r'DONE ' + re.escape(ident) + r' [0-9]{1,3}', reply):
                    raise ValueError('completion')
                status = int(reply.rsplit(' ', 1)[1])
                if status > 255:
                    raise ValueError('status')
                frame(conn, op='done', id=ident, status=status)
except (OSError, ValueError, EOFError):
    pass
finally:
    if shell_input is not None:
        shell_input.close()
    if owned:
        for node in (path, fifo):
            try:
                os.unlink(node)
            except FileNotFoundError:
                pass
        os.rmdir(root)
'''

# Keep eval in the original shell for cwd and shell-local state. A function and
# a single-iteration loop contain return/break/continue. This is not sandboxing
# against deliberately hostile code running as the user in the same shell.
_LOOP = r'''
__wb_ssh_eval() {
    typeset __wb_rx= __wb_tx= __wb_hold= __wb_phase= __wb_op= __wb_id= __wb_hex= __wb_cmd= __wb_status= __wb_once
    for __wb_once in once; do
        if builtin eval "$1"; then return 0; else return "$?"; fi
    done
    return 2
}
__wb_ssh_run() {
    typeset __wb_rx __wb_tx __wb_hold __wb_phase __wb_op __wb_id __wb_hex __wb_cmd __wb_status
    exec {__wb_rx}< <(__wb_ssh_relay </dev/null) || return
    if IFS= builtin read -r __wb_phase <&"$__wb_rx" && [ "$__wb_phase" = PIPE ] &&
        exec {__wb_hold}<>"$__wb_ssh_fifo"; then
        if exec {__wb_tx}>"$__wb_ssh_fifo"; then
            builtin printf '%s\n' "$__wb_ssh_token" >&"$__wb_tx"
            builtin unset __wb_ssh_token __wb_ssh_python __wb_ssh_path __wb_ssh_fifo
            if IFS= builtin read -r __wb_phase <&"$__wb_rx" && [ "$__wb_phase" = TOKEN ]; then
                exec {__wb_hold}>&-
                __wb_ssh_loop 3<&"$__wb_rx" 4>&"$__wb_tx"
            else
                exec {__wb_hold}>&-
            fi
            if [ -n "$__wb_tx" ]; then exec {__wb_tx}>&-; fi
        else
            exec {__wb_hold}>&-
        fi
    fi
    if [ -n "$__wb_rx" ]; then exec {__wb_rx}<&-; fi
}
__wb_ssh_loop() {
    # zsh needs single-digit literal redirections. Transfer ownership to the
    # function's FD 3/4 aliases, then permanently close the dynamic originals.
    # Direct exec is needed: Bash scopes a close on `builtin exec` to the wrapper.
    exec {__wb_rx}<&- || return
    __wb_rx=
    exec {__wb_tx}>&- || return
    __wb_tx=
    builtin printf 'READY\n' >&4 || return
    while IFS=' ' builtin read -r __wb_op __wb_id __wb_hex <&3; do
        case "$__wb_op" in
            DISABLE) builtin printf 'DISABLED\n' >&4; return ;;
            RUN) ;;
            *) return 1 ;;
        esac
        builtin printf -v __wb_cmd '%b' "$__wb_hex" || return
        builtin printf 'START %s\n' "$__wb_id" >&4 || return
        if __wb_ssh_eval "$__wb_cmd" </dev/null 3<&- 4>&-; then
            __wb_status=0
        else
            __wb_status=$?
        fi
        builtin printf 'DONE %s %s\n' "$__wb_id" "$__wb_status" >&4 || return
    done
}
'''

_BOOT_READ = (
    "IFS= builtin read -rs -d '@' __wb_ssh_boot && "
    "builtin eval 'builtin unset __wb_ssh_boot;' \"$(builtin printf '%s' \"$__wb_ssh_boot\" | /usr/bin/python3 -I -c "
    "'import base64,sys;sys.stdout.buffer.write(base64.b64decode(sys.stdin.buffer.read(),validate=True))')\"; "
    "builtin unset __wb_ssh_boot\n"
)


def _bootstrap(path: str, token: str, marker: bytes) -> bytes:
    relay = (f"__wb_ssh_python={shlex.quote(_RELAY)}\n"
             f"__wb_ssh_path={shlex.quote(path)}\n__wb_ssh_fifo={shlex.quote(path + '.in')}\n"
             f"__wb_ssh_token={shlex.quote(token)}\n"
             '__wb_ssh_relay() { builtin exec /usr/bin/python3 -I -u -c "$__wb_ssh_python" "$__wb_ssh_path"; }\n')
    # The marker only delimits hidden initialization output; it never grants
    # execution. The authenticated Unix channel independently proves readiness.
    marker_arg = "".join(f"\\x{byte:02x}" for byte in marker)
    # A traced shell could echo the relay arguments after the marker. Leave
    # initialization unconfirmed in that case instead of publishing the trace.
    script = ("case $- in *x*) ;; *)\n"
              + f"builtin printf '%b' {shlex.quote(marker_arg)}\n" + relay + _LOOP
              + '\nif [ -n "${ZSH_VERSION-}${BASH_VERSION-}" ]; then __wb_ssh_run; fi\n'
              + 'builtin unset -f __wb_ssh_run __wb_ssh_relay __wb_ssh_loop __wb_ssh_eval\n'
              + 'builtin unset __wb_ssh_python __wb_ssh_path __wb_ssh_token __wb_ssh_fifo\n;; esac\n')
    return _BOOT_READ.encode() + base64.b64encode(script.encode()) + b"@"


class SshTab:
    """Enable only from a clean prompt in the user's Bash or zsh.

    Manual PTY output is for the user, not for an observer: it may include
    authentication. Callers must enforce the separate role/visibility policy.
    """

    def __init__(self, destination: str, rows: int, cols: int):
        if not isinstance(destination, str) or not _ALIAS.fullmatch(destination):
            raise ValueError("SSH tab requires a host alias, not ssh options")
        self._lock = threading.RLock()
        self._home = tempfile.TemporaryDirectory(prefix="wbssh-", dir="/tmp")
        self._local = self._home.name + "/c"
        self._remote = "/tmp/wbssh-" + secrets.token_hex(16) + "/c"
        try:
            self._pty = PtySession(["ssh", "-tt", "-e", "none", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                                    "-o", "RemoteCommand=none", "-o", "PermitLocalCommand=no",
                                    "-o", "ForkAfterAuthentication=no", "-o", "SessionType=default",
                                    "-L", f"{self._local}:{self._remote}", "--", destination])
            try:
                self._pty.resize(rows, cols)
            except BaseException:
                self._pty.close()
                raise
        except BaseException:
            self._home.cleanup()
            raise
        self.pid, self.master_fd = self._pty.pid, self._pty.master_fd
        self.state = "manual"
        self.exit_code: int | None = None
        self.command_id: str | None = None
        self._sock: socket.socket | None = None
        self._seen: set[str] = set()
        self._in = bytearray()
        self._out = bytearray()
        self._token = ""
        self._marker = b""
        self._hidden_tail = b""
        self._init_error_shown = False
        self._retry_at = 0.0
        self._deadline: float | None = None
        self._disabling = False
        self._started = False
        self._disposed = False
        self._returncode: int | None = None

    def write(self, data: bytes) -> int:
        with self._lock:
            self.poll()
            if self.state != "manual":
                return 0
            return self._pty.write(data)

    def resize(self, rows: int, cols: int) -> None:
        with self._lock:
            if not self._disposed:
                self._pty.resize(rows, cols)

    def read_available(self) -> bytes:
        with self._lock:
            if self._disposed:
                return b""
            data = self._pty.read_available()
            if not self._marker:
                return data
            if self.state in ("unknown", "closed"):
                self._hidden_tail = b""
                if not self._init_error_shown:
                    self._init_error_shown = True
                    return (b"\r\n[Workbench] SSH initialization could not be confirmed. "
                            b"Close this tab and open a new SSH tab to recover.\r\n")
                return b""
            combined = self._hidden_tail + data
            start = combined.find(self._marker)
            if start < 0:
                self._hidden_tail = combined[-(len(self._marker) - 1):]
                return b""
            result = combined[start + len(self._marker):]
            self._marker, self._hidden_tail = b"", b""
            return result

    def enable(self) -> None:
        with self._lock:
            self.poll()
            if self.state != "manual" or self._pty.pending_write_bytes:
                raise RuntimeError("SSH initialization needs a clean manual prompt and empty input queue")
            self._token = secrets.token_hex(24)
            self._marker = b"\x1eWB:" + self._token.encode() + b"\x1f"
            self._hidden_tail = b""
            self._init_error_shown = False
            self.state = "connecting"
            self._retry_at = time.monotonic()
            self._deadline = self._retry_at + _CONNECT_SECONDS
            try:
                if not self._pty.write_frame(_bootstrap(self._remote, self._token, self._marker)):
                    raise RuntimeError("SSH initialization could not be queued")
            except (OSError, RuntimeError):
                self._fail()
                raise

    def disable(self) -> None:
        with self._lock:
            self.poll()
            if self.state != "ready":
                raise RuntimeError("SSH input can only be returned from ready")
            self.state = "connecting"
            self._disabling = True
            self._deadline = time.monotonic() + _CONNECT_SECONDS
            self._enqueue({"op": "disable"})

    def submit(self, command_id: str, command: str) -> None:
        with self._lock:
            self.poll()
            if self.state != "ready":
                raise RuntimeError("SSH receiver is not ready")
            if (not isinstance(command_id, str) or not _ID.fullmatch(command_id)
                    or command_id in self._seen or len(self._seen) >= 4096):
                raise ValueError("invalid or reused SSH command ID")
            if not isinstance(command, str) or not command.strip() or "\x00" in command:
                raise ValueError("invalid SSH command")
            self._enqueue({"op": "run", "id": command_id, "command": command})
            self._seen.add(command_id)
            self.command_id, self.exit_code = command_id, None
            self.state, self._started = "running", False
            self._deadline = time.monotonic() + _CONNECT_SECONDS

    def _enqueue(self, value: dict) -> None:
        data = (json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
        if len(data) > _MAX:
            raise ValueError("SSH control frame too large")
        if self._sock is None or self._out:
            raise RuntimeError("SSH control channel is not idle")
        self._out.extend(data)

    def _disconnect(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._in.clear()
        self._out.clear()

    def _fail(self) -> None:
        self._disconnect()
        self._deadline = None
        self._disabling = False
        self.state = "unknown"

    def _connect(self, now: float) -> None:
        if now < self._retry_at:
            return
        self._retry_at = now + 0.1
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.setblocking(False)
            if sock.connect_ex(self._local) != 0:
                sock.close()
                return
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self._enqueue({"op": "hello", "token": self._token})

    def _accept(self, value: object) -> None:
        if not isinstance(value, dict):
            raise ValueError("bad SSH control reply")
        if self.state == "connecting":
            if self._disabling and value == {"op": "disabled"}:
                self._disconnect()
                self._disabling = False
                self.state = "manual"
            elif not self._disabling and value == {"op": "ready", "token": self._token}:
                self.state = "ready"
            else:
                raise ValueError("unexpected SSH control handshake")
            self._deadline = None
            return
        if self.state != "running" or value.get("id") != self.command_id:
            raise ValueError("unbound SSH control reply")
        if not self._started and value == {"op": "started", "id": self.command_id}:
            self._started = True
            self._deadline = None
            return
        code = value.get("status")
        if (self._started and set(value) == {"op", "id", "status"} and value["op"] == "done"
                and type(code) is int and 0 <= code <= 255):
            self.state, self.exit_code = "ready", code
            return
        raise ValueError("unexpected SSH command reply")

    def poll(self) -> int | None:
        with self._lock:
            if self._disposed or self._returncode is not None:
                return self._returncode
            self._returncode = self._pty.poll()
            if self._returncode is not None:
                self._disconnect()
                self.state = "closed"
                self._home.cleanup()
                return self._returncode
            now = time.monotonic()
            if self._deadline is not None and now >= self._deadline:
                self._fail()
            try:
                if self.state in ("manual", "connecting") and not self._disabling:
                    self._pty.flush_writes()
                if self.state == "connecting" and not self._disabling and self._sock is None:
                    self._connect(now)
                sock = self._sock
                if sock is None:
                    return None
                if self._out:
                    try:
                        sent = sock.send(self._out)
                        if sent == 0:
                            raise EOFError
                        del self._out[:sent]
                    except BlockingIOError:
                        pass
                try:
                    data = sock.recv(_MAX)
                except BlockingIOError:
                    return None
                if not data:
                    raise EOFError
                self._in.extend(data)
                while self._sock is sock and (end := self._in.find(b"\n")) >= 0:
                    if not 0 < end < _MAX:
                        raise ValueError("invalid SSH reply frame")
                    line = bytes(self._in[:end])
                    del self._in[:end + 1]
                    self._accept(json.loads(line))
                if len(self._in) >= _MAX:
                    raise ValueError("oversize SSH reply")
            except (ValueError, UnicodeError):
                self._fail()
            except (OSError, EOFError):
                if self.state == "connecting" and not self._disabling and not self._in:
                    # OpenSSH can accept the local Unix connection before the
                    # remote listener exists. No execution frame has been sent.
                    self._disconnect()
                else:
                    self._fail()
            return None

    def close(self) -> None:
        with self._lock:
            if self._disposed:
                return
            self._disposed = True
            self.state = "closed"
            self._disconnect()
            try:
                self._pty.close()
                self._returncode = self._pty.returncode
            finally:
                self._home.cleanup()
