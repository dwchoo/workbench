"""One Host's user-selected executor, independent of its current PTY input owner."""
from __future__ import annotations

import codecs
from hashlib import sha256
import threading
from dataclasses import dataclass
from typing import Any
from contextlib import contextmanager
from collections import deque
import re
import unicodedata

import pyte
from uuid import uuid4

from workbench.terminal.vt_g1.screen import TerminalByteStream, TerminalScreen


class HostDisplay:
    """A private display replica, never a replay tap or a terminal writer."""
    def __init__(self):
        self.reset_grid(32, 120)
        self.events = deque(maxlen=96)
        self.serial = 0
        self.truncated_at = 0

    def reset_grid(self, rows, cols):
        self.screen = TerminalScreen(cols, rows, history=0, reply=None)
        self.stream = TerminalByteStream(self.screen)
        self.hidden = False

    def feed(self, data, *, record=True):
        if record and len(data) > 32768:
            self.serial += 1  # Even a discarded chunk with no printable suffix advances the cursor.
            self.truncated_at = self.serial
        # Keep printable display changes only. Drop OSC/DCS payloads even across reads.
        for part in re.split(rb"(\x1b(?:[\]P_X^]|\\)|\x07)", data[-32768:]):
            if part in (b"\x1b]", b"\x1bP", b"\x1b_", b"\x1bX", b"\x1b^"):
                self.hidden = True
            elif part in (b"\x1b\\", b"\x07"):
                self.hidden = False
            elif part and not self.hidden:
                self.stream.feed(part)
                if not record:
                    continue
                plain = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", part)
                self.serial += 1
                if len(plain) > 1024:
                    self.truncated_at = self.serial
                self.events.append((self.serial, plain[-1024:].decode("utf-8", "replace")))

    def read(self, cursor, sensitive):
        def clean(value):
            for secret in sensitive:
                if secret:
                    value = value.replace(secret, "[redacted]")
            return "\n".join("[redacted]" if PRIVATE.search(line) else
                             "".join(c for c in line if not unicodedata.category(c).startswith("C"))
                             for line in value.splitlines())[-4096:]

        offset = int(cursor) if cursor.isdecimal() and len(cursor) <= 16 else 0
        output = "".join(data for seq, data in self.events if seq > offset)
        return {"screen": clean("\n".join(line.rstrip() for line in self.screen.display).strip()),
                "changes": clean(output), "cursor": str(self.serial),
                "truncated": offset < self.truncated_at or len(output) > 4096
                or bool(self.events and self.events[0][0] > offset + 1)}


PRIVATE = re.compile(r"(?i)pass(?:word|phrase)|token|credential|bearer|secret|api[_ -]?key|"
                     r"authorization|private key|verification code|비밀번호|인증|otp\b|sk-[\w-]{10,}")


class HostControl:
    def __init__(self):
        self.lock = threading.RLock()
        self.executor = "worker"
        self.epoch = str(uuid4())
        self.worker_output = HostDisplay()
        self.manual = HostDisplay()
        self.input_private = False
        self.echo_expected = None
        self.echo_seen = sha256()
        self.submitted = False
        self.initial_epoch = self.epoch
        self.seen = set()

    def resize(self, rows: int, cols: int) -> None:
        with self.lock:
            self.manual.screen.resize(rows, cols)

    def protect_input(self, data: bytes, at_prompt: bool) -> None:
        """Track a plain prompt line across keystrokes without retaining its text."""
        if not data:
            return
        with self.lock:
            if not self.input_private and at_prompt:
                self.decoder = codecs.getincrementaldecoder("utf-8")()
                self.echo_expected = sha256()
                self.echo_seen = sha256()
                self.wrap_seen = sha256()
                self.echo_suffix = b""
                self.echo_column = self.manual.screen.cursor.x
                self.submitted = False
            self.input_private = True
            line = data.removesuffix(b"\r") if data.endswith(b"\r") else data.removesuffix(b"\n")
            if self.echo_expected is not None:
                submitted = len(line) != len(data)
                try:
                    # Readline highlights a single bracketed paste, then redraws it on Enter.
                    # Match the entire redraw; edits and multiline pastes still fail closed.
                    paste = line.startswith(b"\x1b[200~") and line.endswith(b"\x1b[201~")
                    if paste:
                        line = line[6:-6]
                    text = self.decoder.decode(line, final=submitted or paste)
                    printable = text.isprintable()
                except UnicodeDecodeError:
                    printable = False
                if self.submitted or not printable:
                    self.echo_expected = None  # edits, paste or another line before the next prompt
                else:
                    width = sum(pyte.screens.wcwidth(char) for char in text)
                    self.echo_column += width
                    if paste:
                        self.echo_expected.update(b"\x1b[7m" + line + b"\x1b[27m" + b"\b" * width)
                    self.echo_expected.update(line)
                    self.submitted = submitted

    def display(self, data: bytes, at_prompt: bool) -> None:
        with self.lock:
            if self.input_private:
                visible = b""
                screen = self.manual.screen
                wrapped = self.echo_expected is not None and self.echo_column > screen.columns
                if self.echo_expected is not None:
                    line, newline, tail = data.partition(b"\n")
                    # Readline may repaint the last cell as X CR X at a wrap.
                    # Verify the complete echo both ways, even across PTY reads.
                    self.echo_seen.update(line.replace(b"\r", b""))
                    redraw = re.sub(rb"([ -~])\r\1", rb"\1", self.echo_suffix + line)
                    keep = 0 if newline else 2 if redraw.endswith(b"\r") else 1
                    split = max(0, len(redraw) - keep)
                    self.wrap_seen.update(redraw[:split].replace(b"\r", b""))
                    self.echo_suffix = redraw[split:]
                    if newline:
                        if self.submitted and self.echo_expected.digest() in (
                                self.echo_seen.digest(), self.wrap_seen.digest()):
                            # The echo consumes a row even when its text is private.
                            self.manual.feed(b"\r\n", record=False)
                            visible = tail
                            self.input_private = False
                        self.echo_expected = None
                # Redraws, edits and hidden lines can displace any earlier row. Discard
                # uncertain cells, keeping only verified output and no private glyphs.
                if wrapped or (self.input_private and (self.echo_expected is None or at_prompt)):
                    self.manual.reset_grid(screen.lines, screen.columns)
                    self.echo_column = 0
                # On ambiguity, suppress the whole interval through a verified prompt.
                if at_prompt:
                    self.input_private = False
                    self.echo_expected = None
                if self.echo_expected is None:
                    self.echo_suffix = b""
                data = visible
            if data:
                self.manual.feed(data, record=self.executor == "manager")

    def observe(self, role, args, attached, sensitive):
        with self.lock:
            manual = role == "manager" and self.executor == "manager"
            cursor = args.get("cursor") or ""
            if not isinstance(cursor, str) or len(cursor) > 96:
                return {"status": "rejected", "reason": "invalid_cursor"}
            episode, _, positions = cursor.partition(":")
            offset, _, worker_offset = positions.partition(":")
            changed = bool(cursor and episode != self.epoch)
            if changed:
                offset = worker_offset = ""
            source = self.manual if manual else self.worker_output
            result = source.read(offset, sensitive)
            worker = self.worker_output.read(worker_offset, sensitive) if role == "manager" else None
            return {"status": "ok", "executor": self.executor, "epoch": self.epoch,
                    "attached": attached, "manual_shared": manual, "reset": changed,
                    "worker_output": worker,
                    **result, "cursor": f"{self.epoch}:{result['cursor']}:{self.worker_output.serial}"}

    def view(self):
        with self.lock:
            return {"executor": self.executor, "epoch": self.epoch, "pending": None}

    def change_shell(self, rows, cols):
        """A new SSH channel must never inherit login bytes, an observation cursor or a grant."""
        with self.lock:
            self.epoch = str(uuid4())
            self.manual = HostDisplay()
            self.worker_output = HostDisplay()
            self.resize(rows, cols)
            self.input_private = False
            self.echo_expected = None
            self.echo_suffix = b""

    def select(self, executor, epoch):
        with self.lock:
            if executor not in ("worker", "manager") or epoch != self.epoch:
                raise ValueError("host selection changed; refresh before selecting")
            if executor != self.executor:
                self.executor = executor
                self.epoch = str(uuid4())
                self.manual.events.clear()
                self.manual.serial = self.manual.truncated_at = 0
            return self.view()


@dataclass
class HostAccess:
    """Bind a bridge call to one pane, executor selection, role session and Task run."""
    backend: Any
    peer: Any
    pane: Any
    epoch: str
    task: Any
    commands: tuple[str, ...]
    session: tuple[str, int]
    explicit_shell: bool = False

    def __post_init__(self):
        # A delayed completion keeps the original main identity even after a restart.
        self.shell_id = "main" if self.pane is self.backend.shell else self.pane.session_id

    @property
    def role(self):
        return self.peer.role.value

    @staticmethod
    def scope(backend, pane, task_id, explicit, role):
        flow = backend.flow
        if hasattr(flow, "host_scope"):
            key = "main" if backend.shell is pane else pane.session_id
            return flow.host_scope(key, pane.generation, task_id, explicit=explicit, role=role)
        return flow.active_task(), tuple(flow.active_commands() or ())

    @classmethod
    def capture(cls, backend, peer, request, *, pane=None):
        pane = backend.shell if pane is None else pane
        role = peer.role.value
        session = (request.get("session_id"), request.get("generation"))
        if (pane is None or pane.exited() or backend._bridge_peer(peer.role) is not peer
                or session != (peer.session_id, peer.generation)):
            raise ValueError("host_session_changed")
        control = pane.host_control
        with control.lock:
            epoch = request["args"].get("epoch")
            if epoch is None and role == "worker" and pane is backend.shell and pane.generation == 1:
                epoch = control.initial_epoch
            if role != control.executor or epoch != control.epoch:
                raise ValueError("host_executor_changed")
        explicit = request.get("explicit_shell", False)
        task, commands = cls.scope(backend, pane, request.get("shell_task_id"), explicit, role)
        if request.get("bound_run") is not None and getattr(task, "run_id", None) != request["bound_run"]:
            raise ValueError("host_run_changed")
        if task and (not task.approved or task.kind != "work"):
            raise ValueError("host_scope_unavailable")
        return cls(backend, peer, pane, epoch, task, commands, session, explicit)

    def authorize(self, command):
        # Worker matching and refusal journaling belong to TerminalService.
        if self.role == "manager":
            if (not isinstance(command, str) or not command.strip() or len(command) > 1024
                    or not command.isprintable() or PRIVATE.search(command)):
                raise ValueError("invalid_command")
            if self.commands and command not in self.commands:
                raise ValueError("not_in_task_commands")

    @contextmanager
    def transmission(self, port):
        # Same order as an approved experiment: flow, then pane, then a selection decision.
        control = self.pane.host_control
        with self.backend.flow._lock, self.pane.io_lock, control.lock:
            if hasattr(self.pane, "refresh_inline"):
                self.pane.refresh_inline()
            current = (self.backend.shell is self.pane or
                       getattr(self.backend.shell_tabs.extra.get(self.pane.session_id), "pane", None) is self.pane)
            if (not current or port.generation != self.pane.generation
                    or self.backend._bridge_peer(self.peer.role) is not self.peer
                    or self.session != (self.peer.session_id, self.peer.generation)
                    or self.role != control.executor or self.epoch != control.epoch
                    or self.scope(self.backend, self.pane, getattr(self.task, "task_id", None),
                                  self.explicit_shell, self.role)
                    != (self.task, self.commands)):
                raise ValueError("host_authority_changed")
            yield
