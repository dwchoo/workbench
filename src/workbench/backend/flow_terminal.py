"""C-D68 (1): the worker OMP's ``terminal`` tool, its only way to run a command.

The worker's bridge tool ``terminal`` reaches the backend as a ``tool_request``
frame on the authenticated G3 bridge socket; the backend routes it here, not
through ``HandoffService.handle`` (which answers at once): this call may wait.

- Where it runs: in the product host shell (the persistent shell in the host
  terminal pane), visible to the user, through the managed dispatch an
  experiment run uses: the shell must be a clean user-owned prompt with no job,
  no typed line and no request in flight (C-D65 (2)); then user input is held,
  ``wb-handoff`` puts the parent into its control wait, the manager claims it
  and the command is submitted to a child interpreter (``<shell> -c <command>``)
  that inherits the parent's cwd and exported environment. The user sees the
  output in the host pane (the pane keeps every byte; the service only reads a
  copy).
- What the user sees (p27-cd68-fix-03, smoke-01 P1): the child prints
  ``[worker] $ <command>`` into the host pane before the command runs; the
  child is ``<shell> -c 'printf ...; exec "$0" -c "$1"' <shell> <command>``, so
  the command itself still runs exactly as ``<shell> -c <command>`` (same PID,
  ``$0``, no positional parameters) and nothing is typed into the parent
  shell or its history. While the command holds the host shell,
  ``host_operator()`` is ``worker`` (the UI shows the worker as the user of
  the host terminal; smoke-01 P2).
- Where (C-D68 (7)): the host shell's current directory, where the user last
  cd'd. Nothing changes the parent shell's directory (no ``cd`` is typed; a
  ``cd`` inside the command stays in the child), so nothing is restored
  afterwards. The directory used is the parent's cwd read from /proc (never
  typed) before anything is typed and again just before the submit (input is
  held in between); the result and the journal record it.
- After the exit the shell is given back to the user (as ``TaskFlow._give_back``
  does).
- Refusals type nothing: a busy, typing, job-holding, foreign-owned or missing
  host shell, an experiment run that is active or starting, or a pending
  directory restore of an experiment are ``host_terminal_busy``; a paused
  Workbench is ``paused`` for a new command only (a command already running
  continues and ``command: null`` still returns its state); a new command while
  one runs is ``terminal_command_running``. No Task is needed (the journal then
  has ``task_id: null``). CS-O01: after the manager cancelled a free-work Task,
  the first task-less command is refused once (``task_cancelled``) until the
  cancel notice is in the worker's session or a newer Task exists; task-less
  commands while that cancelled Task is the newest carry ``after_cancel_of``.
- One command at a time. The tool call waits up to ``WAIT_SECONDS`` (120 s, fixed;
  C-D68 (9): the worker sets no wait): ``exited`` gives the exit code, a bounded output tail and
  the full log file; otherwise ``running``: the command keeps running and the
  worker ends its turn (C-D68 (8); no re-wait loop). A call with ``command:
  null`` never waits (C-D68 (10)): it returns at once the running state (the
  output not yet returned, elapsed time) or the finished result, which then
  counts as received; it does not hold back the checks. Aborting
  the tool call stops only the waiting (the bridge answers it, the command
  continues) and the bridge sends ``terminal_wait_abandoned`` so that call does
  not count as having received the result. A call abandoned before its command
  was submitted runs nothing (``aborted``; checked before anything is typed and
  again just before the submit, the shell is given back). A result the bridge
  server could not write to the session that asked (session replaced, socket
  closed) is reported through ``undelivered`` and counts the same as an abandon
  (p27-cd68-fix-01).
- Notices (C-D68 (8)) through ``notify`` (the backend's bridge ``notice`` frame
  to the worker, under the worker's delivery lock, so never into the same turn
  as a mailbox delivery): while a command runs and no ``terminal`` call waits
  for it, a ``terminal_check`` every ``CHECK_INTERVAL`` (60 s; counted from the
  start, the last check sent or the last waiting call's return) with the
  command, cwd, elapsed time, the output since the last check (bounded) and the
  log path. A worker that is busy (``deferred``) keeps one pending check; checks
  due meanwhile are merged into it (``coalesced_count``) and it carries the
  latest output when it is sent. Paused: no check (skipped). On the exit, when
  no live ``terminal`` call waits for it (or got it), one ``terminal_done``
  notice (command, cwd, status, exit code or signal, output tail, log path,
  duration): busy -> retried until delivered, paused -> held until the resume,
  ``unknown``/``rejected`` -> never resent; never twice. The notice of an
  earlier command survives a new command. C-D70 (p27-cd70-02 Q3): a command a
  previous worker OMP session started goes, while its Task has not been
  re-delivered to the current worker session, to the manager instead
  (``worker_terminal_done``: command id, status, exit code or signal, log
  path; no output) through ``notify_manager``; ``done_target`` decides per
  attempt. ``tick`` (the notifier thread, or a
  test with a fake ``clock``) does all of it.
- Experiment runs and terminal commands exclude each other through one
  ``HostGate`` (the experiment's whole run vs. the command from its idle check
  to its give-back); the shell's own automation hold makes the last step
  atomic.
- Journal: every request, refusal, start, end and result goes to the handoff
  journal (``workflow/handoffs.jsonl``) with the command text, times, exit code,
  log path and refusal reason, each check (``terminal_check``: sent, merged,
  deferred, skipped_paused, unknown, rejected) and the completion notice
  (``terminal_notice``: pending, deferred, held_paused, sent, unknown,
  rejected, not_needed); output is only in the log file
  (``workflow/terminal/<command_id>.log``, 0600, at most ``LOG_MAX`` bytes) and
  no environment value is stored (a command carrying one is refused).
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from workbench.backend.host_control import HostAccess
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from workbench.backend.command_stop import CommandStopService, StopTarget
from workbench.backend.command_stop_owner import COMMAND_ID, register_target, report_ended, stop_marks
from workbench.backend.flow import (
    HandoffService, environment_value_findings, rejected,
)
from workbench.contracts.v1 import ActorRole
from workbench.storage.log_raw.port import DisabledSegmentedRawPort, raw_read_command, command_source
from workbench.terminal.shell_g2.lifecycle import RUN_REQUEST_MAX, encode_run, normalize_run

TERMINAL_TOOL = "terminal"
ABANDON_TOOL = "terminal_wait_abandoned"  # the bridge: a terminal call stopped waiting (abort or its timeout)
WAIT_SECONDS = 120  # C-D68 (9): the first wait, fixed (no worker-supplied timeout)
DEFAULT_TIMEOUT = WAIT_SECONDS  # the earlier name
COMMAND_MAX = 8192
TAIL_BYTES = 8192
TAIL_LINES = 200
LOG_MAX = 64 * 1024 * 1024  # the per-run raw log limit of the operating contract
PREPARE_WAIT = 3.0  # the control wait, as in an experiment start
RETURN_WAIT = 5.0  # after a failed start whose wb-handoff Workbench typed: how long a late control wait is awaited
HOLD_REASON = "Workbench is running the worker's terminal command"
TERMINAL_DIRECTORY = "terminal"  # under DataLayout.workflow
CHECK_INTERVAL = 60  # C-D68 (8): 1 minute
NOTICE_RETRY = 2.0  # a busy or unreachable worker: the next delivery attempt
NOTIFIER_TICK = 0.5
CALLS_KEPT = 256  # terminal calls remembered for a late abandon signal
# Call-key results kept to replay a resent call (``terminal_duplicate``). The oldest key is evicted first (insertion
# order); an interim ``stopping`` result is never kept, so a resend of it asks the stop service again. 256 matches
# CALLS_KEPT and the stop service's ENDED_KEPT: a bridge resends a call right after its own timeout, long before 256
# other calls, so a live resend always finds its key. A resend of an evicted key is handled as a new call: a command
# key starts the command again, a stop key stops again, and the stop service still answers a stop it remembers with
# ``repeat: true`` (its own idempotency); only a stop older than ENDED_KEPT ended commands then reads ``not_found``.
RESULTS_KEPT = 256
_KEYS = frozenset({"command", "stop"})
STOP_MARKS = ("stopped_by", "stop_signal")  # on a command a stop signalled: who stopped it, the last signal sent
# The child prints the command line for the user, then becomes ``<shell> -c <command>`` (same PID).
ECHO_SCRIPT = 'printf \'[worker] $ %s\\n\' "$1"; exec "$0" -c "$1"'
_ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P^_][^\x1b]*\x1b\\|\x1b[@-Z\\-_]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

RUNNING_DETAIL = ("The command keeps running in the host terminal. End your turn now with one short text line (for "
                  "example 'Waiting for the Workbench notice.'), never an empty reply. Do not use the wait tool or "
                  "repeated terminal calls to wait for it, and do not start another command (a new one is refused "
                  "until it ends). Do not send progress reports about it unless the user or the manager asks or a "
                  "check shows a problem: Workbench sends you a check every 60 s while it runs and a completion "
                  "notice when it exits. The user can stop it in the host terminal. To stop it yourself (the user "
                  "asks, or it hangs), call terminal with the stop argument set to this command_id and no command; "
                  "the call waits for the final state.")
CHECK_INSTRUCTION = ("Workbench check (automatic, every 60 s while your terminal command runs). Look at the new "
                     "output for errors or a hang. Do not start another command and do not wait for it. "
                     "Use to_manager only for a new actionable problem or a needed manager decision, or an "
                     "explicitly requested status; do not repeat the same issue without new actionable evidence "
                     "(with no Task, tell the user only about actionable problems). Do not send routine progress, "
                     "percentages, elapsed/remaining time, budget updates, intermediate completions or 'no errors' "
                     "reports. An automatic check is not a request for a report or acknowledgement. "
                     "End your turn with one short local text line (never an empty reply). The completion notice "
                     "follows when the command exits.")
DONE_INSTRUCTION = ("Workbench notice: command ended. Continue the task using the result and terminal observe:true for in-memory "
                    "output. Report gaps; read archived logs only on explicit user request.")
MANAGER_DONE_INSTRUCTION = ("Workbench notice (information): a terminal command the previous worker OMP session started "
                            "has ended; the current worker session has not received the Task yet. It is listed in "
                            "workbench_status (commands_run) and in the Task re-sent with your next follow-up. Do not "
                            "run it again yourself.")
BUSY_DETAIL = ("Nothing was run. The host terminal runs a command only when it is free (the user's idle prompt, "
               "no job, no typed line, no experiment run). Do not work around it; try again later or tell the "
               "manager with to_manager.")
# CS-O01 (FU-D03): the one refusal of a task-less command after a free-work Task was cancelled
CANCEL_FENCE_DETAIL = ("Task {task_id} was cancelled; this command was not run. If it is not part of "
                       "the cancelled Task, call again and it runs.")
ABORTED_DETAIL = "The call was aborted before the command started: nothing was run."
# C-D69 (6)(c): a command too long for one host shell request runs from a script file Workbench writes
SPILL_SCRIPT = 'printf \'[worker] $ %s\\n\' "$1"; exec "$0" "$2"'
HOST_COMMAND_LABEL = 120  # characters of the running command's first line in the UI snapshot (CS-O10)
SPILL_SHOWN = 200  # characters of the command's first line shown for a script-run command
NOT_IN_TASK_DETAIL = ("Nothing was typed into the host terminal: this Task lists the exact commands to run, and this "
                      "command is not one of them (Workbench compares the text as given). Run the listed commands "
                      "exactly as given, in order; if none fits, report blocked to the manager with to_manager. "
                      "Allowed commands:\n{listing}")
RUNS_KEPT = 64  # commands remembered per Task for the done report's list (C-D69 (6)(d))
TASKS_KEPT = 32
START_FAILED_DETAIL = "The command was not started; the host terminal is the user's again."
START_FAILED_UNCONFIRMED = ("The command was not started, and Workbench could not confirm that the host terminal is "
                            "back at the user's prompt (input owner {owner}, mode {mode}). Do not retry: report "
                            "blocked to the manager with to_manager. The user can take the host terminal back "
                            "(prefix t, then c); if that does not work, force-kill it (prefix Ctrl-k) and press Enter for "
                            "a new shell.")
_UNKNOWN_SHELL = "/usr/bin/bash"  # sizing only, when the port does not name its shell
_SIZING_ID = str(uuid4())  # a request id has this length
HELD_DETAIL = ("Nothing was run: Workbench holds automatic work now (reason in this result: boot confirmation, "
               "metadata storage or a model error). A command already running continues. End your turn; do not "
               "retry in a loop.")
PAUSED_DETAIL = ("Nothing was run: the user paused Workbench automation. A command already running continues. "
                 "Wait for the user's resume.")


class _CallAbandoned(RuntimeError):
    """The bridge stopped waiting for this call before its command was submitted."""


class HostGate:
    """One Workbench owner of the product host shell at a time: an experiment run or a terminal command.

    Not re-entrant. ``check`` runs under the gate lock (it may take the flow
    lock; the flow never holds its lock while it acquires the gate).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.owner: str | None = None

    def acquire(self, owner: str, check: Callable[[], str | None] | None = None) -> str | None:
        """None when ``owner`` now holds the gate, else why not (nothing held)."""
        with self._lock:
            if self.owner is not None:
                return self.owner
            if check is not None:
                try:
                    reason = check()
                except Exception as exc:  # an unknown state never lets a command start
                    reason = f"check_failed:{type(exc).__name__}"
                if reason is not None:
                    return reason
            self.owner = owner
            return None

    def release(self, owner: str) -> None:
        with self._lock:
            if self.owner == owner:
                self.owner = None


def stop_target(args: Mapping[str, Any]) -> str | None:
    """The ``command_id`` a validated ``terminal`` call asks to stop; None for null or an empty ``stop`` (unused)."""
    stop = args.get("stop")
    return stop if isinstance(stop, str) and stop.strip() else None


def validate_terminal_arguments(args: object) -> list[str]:
    """Errors naming the field and the expected value (never the value sent)."""
    if not isinstance(args, dict):
        return ["arguments: must be an object {command, stop?}"]
    errors = [f"{name}: unknown field; only command and stop" for name in sorted(set(args) - _KEYS)]
    command = args.get("command")
    if command is not None and (not isinstance(command, str) or len(command) > COMMAND_MAX or "\x00" in command):
        errors.append(f"command: a shell command string (at most {COMMAND_MAX} characters, no NUL; one longer than "
                      "a host shell request runs from a script file Workbench writes), or null for the current state")
    stop = args.get("stop")
    if stop is not None:
        if not isinstance(stop, str):
            errors.append("stop: a command_id (uuid) string, or null")
        elif stop.strip():
            if not COMMAND_ID.fullmatch(stop):
                errors.append("stop: a command_id (lowercase canonical uuid), or null")
            if isinstance(command, str) and command.strip():  # a blank command is "not used" (strict schema)
                errors.append("stop: cannot be combined with command; give command null to stop a command")
    return errors


def command_request_bytes(executable: str, command: str) -> int:
    """C-D69 (5)(b): the size of the control line ``dispatch_managed`` would write for this command
    (``RUN:`` + base64 of the request JSON with the display wrapper); at most ``RUN_REQUEST_MAX``."""
    argv = [executable, "-c", ECHO_SCRIPT, executable, command]
    return len(f"RUN:{encode_run(normalize_run(executable, argv, _SIZING_ID))}\n".encode())


def _exact(command: str) -> str:
    """The text compared for the Task's exact commands: only trailing ASCII space, tab and newline are ignored
    (the shell keeps every other trailing character, e.g. \\r, \\v, \\f, \\xa0, in the last word)."""
    return command.rstrip(" \t\n")


def shown_command(command: str, limit: int = SPILL_SHOWN) -> str:
    """The command's first line, at most ``limit`` characters; `` …`` when anything is left out."""
    first, _, rest = command.strip("\n").partition("\n")
    cut = first[:limit]
    return cut + (" …" if rest or len(first) > limit else "")


def spill_shown(executable: str, command: str, script: Path | str) -> str:
    """The pane/argv text of a script-run command: its first line and the script path, cut (never failed) so
    that the whole request stays within ``RUN_REQUEST_MAX``; the path alone when no first line fits."""
    def build(limit: int) -> str:
        return f"{shown_command(command, limit)} (script {script})"

    def fits(text: str) -> bool:
        argv = [executable, "-c", SPILL_SCRIPT, executable, text, str(script)]
        return len(f"RUN:{encode_run(normalize_run(executable, argv, _SIZING_ID))}\n".encode()) <= RUN_REQUEST_MAX

    if fits(build(SPILL_SHOWN)):
        return build(SPILL_SHOWN)
    low, high = 0, SPILL_SHOWN  # the longest first line (in characters) that still fits
    while low < high:
        middle = (low + high + 1) // 2
        if fits(build(middle)):
            low = middle
        else:
            high = middle - 1
    return build(low) if fits(build(low)) else f"(script {script})"


def command_room(executable: str) -> int:
    """The longest plain ASCII command (letters, no quotes or newlines) that fits one request."""
    low, high = 0, RUN_REQUEST_MAX
    while low < high:
        middle = (low + high + 1) // 2
        if command_request_bytes(executable, "a" * middle) <= RUN_REQUEST_MAX:
            low = middle
        else:
            high = middle - 1
    return low


def output_tail(data: bytes) -> tuple[str, bool]:
    """The readable end of the output: at most ``TAIL_LINES`` lines and ``TAIL_BYTES`` bytes."""
    text = _ANSI.sub(b"", data).decode("utf-8", "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", text)
    lines = text.split("\n")
    truncated = len(lines) > TAIL_LINES
    text = "\n".join(lines[-TAIL_LINES:])
    encoded = text.encode("utf-8")
    if len(encoded) > TAIL_BYTES:
        truncated = True
        text = encoded[-TAIL_BYTES:].decode("utf-8", "ignore")
    return text, truncated


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class CommandRuns(list):
    """The commands run for a Task (``runs_for_task``): a plain list of entries, with ``notes`` that say what is
    not complete (rebuilt after a restart, older runs omitted, journal unreadable)."""

    def __init__(self, entries: Iterable[dict[str, Any]] = (), notes: Iterable[str] = ()):
        super().__init__(entries)
        self.notes = list(notes)


@dataclass(eq=False)
class _TaskRuns:
    runs: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # (command_id, entry), start order
    omitted: int = 0  # older runs dropped past ``RUNS_KEPT``


def _run_entry(command: str, log_path: str, script_path: str | None, result: Mapping[str, Any] | None,
               command_id: str | None = None) -> dict[str, Any]:
    """One entry of a done/blocked report's ``commands_run`` (``command_id``: the id ``terminal`` ``stop`` takes)."""
    result = result or {}
    entry: dict[str, Any] = {"command": shown_command(command), "status": result.get("status") or "running",
                             "exit_code": result.get("exit_code"), "signal": result.get("signal"),
                             "duration_seconds": result.get("duration_seconds"), "log_path": log_path}
    if command_id is not None:
        entry["command_id"] = command_id
    if script_path is not None:
        entry["script_path"] = script_path
    for key in ("log_format", "raw_log_ref", "read_command", "raw_source_status", "raw_source_error", *STOP_MARKS):
        if key in result:
            entry[key] = result[key]
    return entry


def _drop_unrun_files(command: "_Command", *, keep_script: bool = False) -> None:
    """A command that never started: remove its (empty) 0600 log and, unless kept, its unused script file."""
    paths = [command.log_path] + ([] if keep_script or command.script_path is None else [command.script_path])
    for path in paths:
        try:
            if path is command.log_path and command.segmented_raw_port is None and path.stat().st_size:
                continue  # not empty: never removed
            path.unlink()
        except OSError:
            pass


@dataclass(eq=False)
class _Command:
    command_id: str
    command: str
    key: dict[str, Any]
    task_id: str | None
    log_path: Path
    access: HostAccess | None = None

    @property
    def owner(self) -> str:
        return self.key.get("role", "worker")

    cwd: str = ""  # the parent shell's directory the child inherits (observed at the submit)
    started_at: str = ""
    started: float = 0.0
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None  # the final result (exited | unknown)
    recent: bytearray = field(default_factory=bytearray)  # the last output bytes, for the tail
    log_bytes: int = 0
    log_truncated: bool = False
    log_error: str | None = None
    segmented_raw_port: DisabledSegmentedRawPort | None = None
    raw_descriptor: dict[str, Any] | None = None
    handoff_typed: bool = False  # Workbench typed wb-handoff for this command (C-D69 (5)(a))
    submitting: bool = False  # the submit to the host shell was attempted (the shell may have the command)
    after_cancel_of: str | None = None  # CS-O01 (FU-D04): a task-less command after this cancelled Task
    script_path: Path | None = None  # C-D69 (6)(c): the command runs from this script file (too long for one request)
    echo: bytes = b""  # the command line the child prints first, still to be skipped (as the PTY shows it)
    # C-D68 (8) notices; ``since`` is guarded by ``lock``, the rest by the service lock.
    lock: threading.Lock = field(default_factory=threading.Lock)
    since: bytearray = field(default_factory=bytearray)  # output since the last check (or waiting call)
    since_dropped: bool = False
    unseen: bytearray = field(default_factory=bytearray)  # output not yet returned by a terminal call (C-D68 (10))
    unseen_dropped: bool = False
    waiters: set = field(default_factory=set)  # keys of terminal calls waiting for it now
    consumed: set = field(default_factory=set)  # keys of terminal calls that got its final result
    check_base: float = 0.0  # the clock time the next check counts from
    check_pending: str | None = None  # the notice_id of the check waiting for an idle worker
    check_coalesced: int = 0
    check_retry_at: float = 0.0
    check_deferred_logged: bool = False
    notice: str = "none"  # none | not_needed | pending | sending | sent | unknown | rejected
    notice_id: str = ""
    notice_due: float = 0.0
    notice_logged: set = field(default_factory=set)

    port: Any = None  # the HostShellPort that runs it: the stop service reads the run identity through it
    stop_registered: bool = False  # the stop service holds it: only then is its end reported there

    summary_revision: int | None = None
    summary_started: bool = False
    summary_observed: int = 0
    summary_failed: bool = False
    summary_capture: Callable[[int, bytes], None] | None = None
    summary_failure: Callable[[], None] | None = None

    def _capture(self, data: bytes, raw_end: int | None) -> None:
        start = self.summary_observed
        self.summary_observed += len(data)
        if self.summary_capture is None or self.summary_failed:
            return
        try:
            if not self.summary_started or (raw_end is not None and raw_end != self.summary_observed):
                raise ValueError("summary observation continuity unknown")
            self.summary_capture(start, data)
        except Exception:
            self.summary_failed = True
            if self.summary_failure is not None:
                try:
                    self.summary_failure()
                except Exception:
                    pass

    def write(self, data: bytes) -> None:
        if data and self.echo:  # the "[worker] $ <command>" line is for the user's pane, not the output
            n = 0
            while n < min(len(data), len(self.echo)) and data[n] == self.echo[n]:
                n += 1
            if n == len(data):
                self.echo = self.echo[n:]
                return
            data, self.echo = (data[n:] if n == len(self.echo) else data), b""
        if not data:
            return
        if self.owner == "worker" and self.port is not None and hasattr(self.port, "observe_worker_output"):
            self.port.observe_worker_output(self.command_id, data)
        self.recent.extend(data)
        if len(self.recent) > 4 * TAIL_BYTES:
            del self.recent[:-4 * TAIL_BYTES]
        with self.lock:
            self.since.extend(data)
            if len(self.since) > 4 * TAIL_BYTES:
                del self.since[:-4 * TAIL_BYTES]
                self.since_dropped = True
            self.unseen.extend(data)
            if len(self.unseen) > 4 * TAIL_BYTES:
                del self.unseen[:-4 * TAIL_BYTES]
                self.unseen_dropped = True
        raw_end = None
        try:
            if self.log_error is not None and self.segmented_raw_port is None:
                return
            if self.segmented_raw_port is not None:
                try:
                    status = self.segmented_raw_port.append(self.raw_descriptor, data)
                    raw_end = status["end"]
                    self.log_bytes += status["stored_bytes"]
                    if status["missing_bytes"]:
                        self.log_truncated = True
                    if status["storage_error"] is not None:
                        self.log_error = status["storage_error"]
                except Exception as exc:
                    self.log_error = type(exc).__name__
                return
            room = LOG_MAX - self.log_bytes
            chunk = data[:max(room, 0)]
            if len(chunk) < len(data):
                self.log_truncated = True
            if not chunk:
                return
            try:
                fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    view = memoryview(chunk)
                    while view:
                        written = os.write(fd, view)
                        view = view[written:]
                finally:
                    os.close(fd)
                self.log_bytes += len(chunk)
            except OSError as exc:  # the command and its observation continue (C-D46)
                self.log_error = type(exc).__name__
        finally:
            self._capture(data, raw_end)

    def tail(self) -> dict[str, Any]:
        text, truncated = output_tail(bytes(self.recent))
        return {"output_tail": text, "output_tail_truncated": truncated or self.log_bytes > len(self.recent)}

    def raw_fields(self) -> dict[str, Any]:
        if self.segmented_raw_port is None:
            return {}
        fields = {"log_format": "segmented-v1", "raw_log_ref": self.raw_descriptor["raw_log_ref"],
                  "read_command": raw_read_command(self.log_path.parents[2], "command", self.command_id)}
        try:
            fields["raw_source_status"] = self.segmented_raw_port.status(self.raw_descriptor)
        except Exception as exc:
            fields["raw_source_error"] = type(exc).__name__
        return fields

    def take_unseen(self) -> tuple[bytes, bool]:
        with self.lock:
            data, dropped = bytes(self.unseen), self.unseen_dropped
            self.unseen, self.unseen_dropped = bytearray(), False
        return data, dropped

    def take_since(self) -> tuple[bytes, bool]:
        with self.lock:
            data, dropped = bytes(self.since), self.since_dropped
            self.since, self.since_dropped = bytearray(), False
        return data, dropped

    def put_back_since(self, data: bytes, dropped: bool) -> None:
        """A check that was not delivered: its output goes before what came meanwhile."""
        with self.lock:
            merged = bytearray(data) + self.since
            self.since_dropped = self.since_dropped or dropped or len(merged) > 4 * TAIL_BYTES
            self.since = merged[-4 * TAIL_BYTES:]


class TerminalService:
    """The backend side of the worker's ``terminal`` tool; see the module docstring."""

    def __init__(self, *, handoffs: HandoffService, host_shell: Callable[[], Any], gate: HostGate,
                 log_root: str | Path,
                 automation: Callable[[], Mapping[str, Any]],
                 paused: Callable[[], bool] = lambda: False,
                 hold: Callable[[ActorRole], str | None] | Callable[[], str | None] = lambda _role: None,
                 activity: Callable[[], str | None] = lambda: None,
                 sensitive_values: Callable[[], Iterable[str]] = lambda: (),
                 active_task: Callable[[], Any] = lambda: None,
                 task_commands: Callable[[], list[str] | None] = lambda: None,
                 poll_interval: float = 0.03,
                 notify: Callable[[Mapping[str, Any]], str] | None = None,
                 notify_manager: Callable[[Mapping[str, Any]], str] | None = None,
                 done_target: Callable[[Mapping[str, Any]], str] | None = None,
                 clock: Callable[[], float] = time.monotonic, check_interval: float = CHECK_INTERVAL,
                 notice_retry: float = NOTICE_RETRY, tick_interval: float = NOTIFIER_TICK,
                 wait_seconds: float = WAIT_SECONDS, subject_log: Any | None = None,
                 subject_capture_failure: Callable[[], None] | None = None,
                 segmented_raw_port: DisabledSegmentedRawPort | None = None,
                 segmented_raw_port_factory: Callable[[], DisabledSegmentedRawPort | None] | None = None,
                 repository_factory: Callable[[], Any] | None = None,
                 command_stop: CommandStopService | None = None,
                 task_status: Callable[[str], str | None] | None = None,
                 forbidden: Callable[[], frozenset[int]] = lambda: frozenset(),
                 cancel_fence: Callable[[], str | None] = lambda: None,
                 after_cancel_of: Callable[[], str | None] = lambda: None):
        self._repository_factory = repository_factory
        # CS-O01 (FU-D03/D04): the cancel fence (consumed by one refusal; the cancelled Task's id, else None) and
        # the cancelled Task a task-less command follows (None once a newer Task exists)
        self._cancel_fence = cancel_fence
        self._after_cancel_of = after_cancel_of
        self._stop_forbidden = forbidden  # pids a stop must never signal (the OMP panes'), offered with each target
        self._task_status = task_status  # a Task's status by id, for the stop audit record (CS-05)
        self._command_stop = command_stop  # the stop registry: this service is its StopTarget provider
        self._handoffs = handoffs
        self._subject_log = subject_log
        self._subject_capture_failure = subject_capture_failure
        self.subject_capture_unknown = False
        self._host_shell = host_shell
        self._gate = gate
        self._log_root = Path(log_root)
        self._segmented_raw_port = segmented_raw_port
        self._segmented_raw_port_factory = segmented_raw_port_factory
        self._automation = automation
        self._paused = paused
        # Adapt legacy zero-argument holds once. A callback failure must never trigger a retry.
        try:
            inspect.signature(hold).bind(ActorRole.WORKER)
        except TypeError:
            self._hold = lambda _role: hold()
        except ValueError:  # opaque callable: require the role-aware contract
            self._hold = hold
        else:
            self._hold = hold
        self._activity = activity
        self._sensitive_values = sensitive_values
        self._active_task = active_task
        self._task_commands = task_commands
        self._runs_lock = threading.Lock()  # never held while calling out
        # Task -> light records of its commands, in start order, and how many older ones were dropped
        # (C-D69 (6)(d)); never the _Command objects (their output buffers would stay)
        self._task_runs: dict[str, _TaskRuns] = {}
        self._poll = poll_interval
        self._lock = threading.Lock()
        self._results: dict[tuple, dict[str, Any]] = {}
        self._inflight: set[tuple] = set()
        self._current: _Command | None = None
        self._starting = False
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # C-D68 (8): checks and the completion notice (module docstring).
        self._notify = notify
        self._notify_manager = notify_manager  # p27-cd70-02 Q3
        self._done_target = done_target
        self._wait_seconds = wait_seconds
        self._clock = clock
        self._check_interval = check_interval
        self._notice_retry = notice_retry
        self._tick_interval = tick_interval
        self._tick_lock = threading.Lock()
        self._wake = threading.Event()
        self._notifier: threading.Thread | None = None
        self._calls: dict[tuple, _Command] = {}  # terminal call key -> the command it waited for
        self._abandoned: dict[tuple, None] = {}  # keys of calls the bridge stopped waiting for
        self._wakeups: dict[tuple, threading.Event] = {}  # waiting call key -> its wake-up (end, peer gone, close)
        self._gone: dict[tuple, None] = {}  # keys of calls whose worker session's connection ended (p27-polish-01)
        self._noticing: list[_Command] = []  # commands whose completion notice is pending

    # -- the journal ----------------------------------------------------------------
    def _mark_subject_unknown(self) -> None:
        self.subject_capture_unknown = True
        if self._subject_capture_failure is not None:
            try:
                self._subject_capture_failure()
            except Exception:
                pass  # terminal ownership and result never depend on the capture indication

    def _journal(self, record: Mapping[str, Any], *, bound_revision: int | None | bool = False) -> Mapping[str, Any] | None:
        try:
            confirmed = self._handoffs.record(record)
        except (OSError, TypeError, ValueError):
            pass  # the effect stands; the tool result still says what happened
        else:
            if confirmed.get("type") in ("terminal_started", "terminal_ended"):
                sink = self._subject_log
                if sink is None:
                    if self._subject_capture_failure is not None:
                        self._mark_subject_unknown()
                    return
                try:
                    active = self._active_task() if confirmed["type"] == "terminal_started" else None
                    revision = (bound_revision if bound_revision is not False else
                                active.revision if active is not None and
                                active.task_id == confirmed.get("task_id") else None)
                    sink.record_terminal(confirmed, revision=revision)
                except Exception:
                    self._mark_subject_unknown()
                    return None  # no confirmed important start for subsequent range attribution

            return confirmed
        return None

    def _configure_summary_capture(self, command: _Command) -> None:
        if self._repository_factory is None:
            return
        command.summary_failure = self._mark_subject_unknown
        try:
            source = command_source(command.command_id, command.task_id, command.summary_revision)
        except ValueError:
            command.summary_failed = True
            self._mark_subject_unknown()
            return
        subject = {"schemaVersion": 1, "kind": "task" if command.task_id else "command",
                   "id": command.task_id or command.command_id}
        def observed(start: int, data: bytes) -> None:
            span = {"schemaVersion": 1, "source": source, "start": start,
                    "end": start + len(data), "digest": sha256(data).hexdigest()}
            with self._repository_factory() as repository:
                identity = repository.record_log_source(subject, span)
            sink = self._subject_log
            if sink is None:
                raise RuntimeError("observed terminal range has no storage sink")
            sink.record_terminal_range(subject, identity, span, observed_at=_now())
        command.summary_capture = observed

    def start(self) -> None:
        """The notifier thread (C-D68 (8)); without a ``notify`` port there are no notices."""
        with self._lock:
            if self._notify is None or self._notifier is not None or self._stop.is_set():
                return
            self._notifier = threading.Thread(target=self._notifier_loop, name="terminal-notifier", daemon=True)
            self._notifier.start()

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            for wakeup in self._wakeups.values():
                wakeup.set()
        for thread in list(self._threads) + ([self._notifier] if self._notifier is not None else []):
            thread.join(timeout)

    def current(self) -> dict[str, Any] | None:
        """The latest command (for a UI or a test): id, command, log path, running or its result."""
        command = self._current
        if command is None:
            return None
        view = {"command_id": command.command_id, "command": command.command, "log_path": str(command.log_path),
                "started_at": command.started_at, "running": not command.done.is_set()}
        view.update(command.raw_fields())
        if command.result is not None:
            view["status"] = command.result.get("status")
        else:
            stopping = self._stop_surface(command)
            view["state"] = stopping["state"] if stopping else "running"
            if stopping:
                view["stop"] = stopping["stop"]
        return view

    def _stop_surface(self, command: _Command) -> dict[str, Any] | None:
        """``{"state": "stopping"|"unknown", "stop": summary}`` while a stop of this running command is under way
        or unconfirmed; None otherwise (and for a command that has ended)."""
        if self._command_stop is None or command.done.is_set():
            return None
        try:
            return self._command_stop.surface(command.command_id)
        except Exception:
            return None

    def commands_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """CS-08: the not yet ended commands run for ``task_id`` (running, stopping or unknown), for the Task views and
        the cancel response; ``[]`` once they ended. A command without a Task (``task_id`` null) belongs to none.

        Limit: between a command's submit and ``_current`` being set it is not listed yet."""
        with self._lock:
            command = self._current
            if command is None or command.task_id != task_id or command.done.is_set():
                return []
            stopping = self._stop_surface(command)
            return [{"command_id": command.command_id, "kind": "terminal", "owner": command.owner,
                     "state": stopping["state"] if stopping else "running", "started_at": command.started_at,
                     "log_path": str(command.log_path), "stop": stopping["stop"] if stopping else None}]

    def running_host_command(self) -> dict[str, Any] | None:
        """CS-O10: the Worker command that has not ended (with or without a Task), for the UI's stop key: id, owner,
        the command's first line (cut to ``HOST_COMMAND_LABEL``) and state (running, stopping or unknown); None when
        no command runs. Limit: between a command's submit and ``_current`` being set it is not listed yet."""
        with self._lock:
            command = self._current
            if command is None or command.done.is_set():
                return None
            stopping = self._stop_surface(command)
            return {"command_id": command.command_id, "owner": command.owner,
                    "label": shown_command(command.command, HOST_COMMAND_LABEL),
                    "state": stopping["state"] if stopping else "running"}

    def watch_state(self) -> dict[str, Any]:
        """C-D70 (1)/(6): whether a worker command runs or its completion notice is still to be sent, and the
        latest command (id, short command, state, exit code or signal, start, log path)."""
        with self._lock:
            command = self._current
            running = self._starting or (command is not None and not command.done.is_set())
            pending = any(item.notice in ("pending", "sending") for item in self._noticing)
            last = None
            if command is not None:
                result = command.result or {}
                stopping = self._stop_surface(command)
                last = {"command_id": command.command_id, "command": shown_command(command.command),
                        "state": (stopping["state"] if stopping else "running") if not command.done.is_set()
                        else result.get("status") or "unknown",
                        "exit_code": result.get("exit_code"), "signal": result.get("signal"),
                        "started_at": command.started_at, "duration_seconds": result.get("duration_seconds"),
                        "log_path": str(command.log_path), "task_id": command.task_id, "owner": command.owner,
                        **command.raw_fields()}
                if stopping:
                    last["stop"] = stopping["stop"]
        return {"running": running, "notice_pending": pending, "operated_by": self.host_operator(), "last": last}

    # -- requests ---------------------------------------------------------------------
    def handle(self, role: ActorRole | str, request: Mapping[str, Any], *,
               host_access: HostAccess | bool | None = None) -> dict[str, Any]:
        """Decide and (if allowed) run one ``terminal`` call; waits at most its timeout; never raises."""
        parsed = HandoffService._parse(role, request)
        if isinstance(parsed, dict):
            self._journal({"type": "terminal_invalid", "reason": parsed["reason"]})
            return parsed
        key, key_dict = parsed.key, parsed.key_dict()
        with self._lock:
            if key in self._results:
                self._journal({"type": "terminal_duplicate", "key": key_dict, "request_id": parsed.request_id})
                return dict(self._results[key])
            if key in self._inflight:
                return {"status": "outcome_unknown", "reason": "duplicate_in_flight"}
            self._inflight.add(key)
        try:
            result = self._handle(parsed, key_dict, key, host_access)
        except Exception as exc:  # the command may have started: its outcome is not known here
            result = {"status": "outcome_unknown", "reason": f"backend_error:{type(exc).__name__}"}
        with self._lock:
            self._inflight.discard(key)
            interim = (isinstance(parsed.args, dict) and stop_target(parsed.args) is not None
                       and result.get("status") == "stopping")
            if not interim:
                self._results[key] = result  # an interim "stopping" is asked again, not replayed
            while len(self._results) > RESULTS_KEPT:
                del self._results[next(iter(self._results))]
        self._journal({"type": "terminal_result", "key": key_dict, "result": _journal_result(result)})
        return dict(result)

    def _handle(self, parsed: Any, key_dict: dict[str, Any], key: tuple,
                host_access: HostAccess | bool | None = None) -> dict[str, Any]:
        if parsed.tool != TERMINAL_TOOL:
            self._journal({"type": "terminal_request", "key": key_dict, "redacted": "unknown_tool"})
            return rejected("unknown_tool")
        if parsed.role is not ActorRole.WORKER and not host_access:
            self._journal({"type": "terminal_request", "key": key_dict, "redacted": "tool_not_allowed_for_role"})
            return rejected("tool_not_allowed_for_role")
        args = parsed.args
        access = host_access if isinstance(host_access, HostAccess) else None
        if isinstance(args, dict) and host_access:
            args = {k: v for k, v in args.items() if k not in ("epoch", "observe", "cursor", "commands")
                    or k != "epoch" and v not in (None, "", [], False)}
        errors = validate_terminal_arguments(args)
        if errors:
            self._journal({"type": "terminal_request", "key": key_dict, "redacted": "invalid_arguments",
                           "errors": errors})
            return rejected("invalid_arguments", errors=errors)
        stop = stop_target(args)
        if stop is not None:
            return self._stop_request(parsed, key_dict, stop)
        command = args.get("command")
        if isinstance(command, str) and not command.strip():
            command = None  # strict schema: a blank optional field means "not used" (D1)
        if command is not None and host_access and access is None:
            return rejected("host_authority_required")
        if command is not None and access and access.role != parsed.role.value:
            return rejected("host_role_changed")
        timeout = self._wait_seconds
        try:
            sensitive = tuple(self._sensitive_values())
        except Exception:
            self._journal({"type": "terminal_request", "key": key_dict, "redacted": "environment_check_unavailable"})
            return rejected("environment_check_unavailable")
        findings = environment_value_findings({"command": command or ""}, sensitive)
        if findings:
            self._journal({"type": "terminal_request", "key": key_dict, "redacted": "environment_value",
                           "fields": findings})
            return rejected("environment_value", fields=findings,
                            detail="Never put environment variable values in a command; use $NAME references.")
        task = self._task_id()
        if access and task != getattr(access.task, "task_id", None):
            return rejected("host_task_changed")
        after = self._after_cancel() if task is None and command is not None else None
        request_record = {"type": "terminal_request", "key": key_dict, "request_id": parsed.request_id,
                          "command": command, "wait_seconds": timeout if command is not None else 0, "task_id": task}
        if after is not None:  # CS-O01 (FU-D04): the audit mark of a task-less command after a cancel
            request_record["after_cancel_of"] = after
        self._journal(request_record)
        deadline = time.monotonic() + timeout
        if command is None:
            return self._fetch(key_dict, key)
        if task is None:
            fenced = self._fenced()
            if fenced is not None:
                return self._refuse(key_dict, "rejected", "task_cancelled",
                                    CANCEL_FENCE_DETAIL.format(task_id=fenced), task_id=fenced)
        refused = self._not_in_task_commands(command, key_dict)
        if refused is not None:
            return refused
        started = self._start(command, key_dict, task, key, access=access, after_cancel_of=after)
        if isinstance(started, dict):
            return started
        return self._await(started, deadline, key)

    def _stop_request(self, parsed: Any, key_dict: dict[str, Any], command_id: str) -> dict[str, Any]:
        """``stop``: not a new command and not a waiter. It never reaches the host terminal, the gate or the
        pause/hold checks; the stop service signals the command's own processes and waits for the final state."""
        if self._command_stop is None:
            return rejected("stop_unavailable")
        self._journal({"type": "terminal_request", "key": key_dict, "request_id": parsed.request_id,
                       "command": None, "stop": command_id, "task_id": self._task_id()})
        return self._command_stop.stop(parsed.role.value, command_id)

    def _not_in_task_commands(self, command: str, key_dict: dict[str, Any]) -> dict[str, Any] | None:
        """C-D69 (6)(b): while the worker's active Task lists commands, only those run (text as given; only
        trailing space, tab and newline are ignored). No Task, or a Task without commands: no restriction."""
        try:
            allowed = self._task_commands()
        except Exception:
            allowed = None
        if not allowed or _exact(command) in {_exact(item) for item in allowed}:
            return None
        listing = "\n".join(f"{index}. {shown_command(item)}" for index, item in enumerate(allowed, 1))
        return self._refuse(key_dict, "not_in_task_commands", "not_in_task_commands",
                            NOT_IN_TASK_DETAIL.format(listing=listing), allowed_commands=list(allowed))

    def _fenced(self) -> str | None:
        """CS-O01: the cancelled Task whose fence refuses this task-less command (None: the fence is not active or
        cannot be read; a task-less command is allowed by C-D68 (7), so an unreadable fence never refuses)."""
        try:
            fenced = self._cancel_fence()
        except Exception:
            return None
        return fenced if isinstance(fenced, str) and fenced else None

    def _after_cancel(self) -> str | None:
        try:
            after = self._after_cancel_of()
        except Exception:
            return None  # the mark is audit only; it never stops a command
        return after if isinstance(after, str) and after else None

    def _task_id(self) -> str | None:
        try:
            active = self._active_task()
        except Exception:
            return None
        return getattr(active, "task_id", None)

    def _refuse(self, key_dict: dict[str, Any], status: str, reason: str, detail: str,
                **extra: Any) -> dict[str, Any]:
        self._journal({"type": "terminal_refused", "key": key_dict, "status": status, "reason": reason})
        return {"status": status, "reason": reason, "detail": detail, **extra}

    def _fetch(self, key_dict: dict[str, Any], key: tuple) -> dict[str, Any]:
        """C-D68 (10): ``command: null`` never waits; it returns the current state at once.

        Running: the output not yet returned by a terminal call (bounded), the
        elapsed time and the running detail; it is not a waiting call, so the
        checks go on. Ended: the result, which counts as received (no
        ``terminal_done`` is sent afterwards).
        """
        command = self._current
        if command is None or command.owner != key[0]:
            return self._refuse(key_dict, "rejected", "no_terminal_command",
                                "No command was run; give a command to run one.")
        self._journal({"type": "terminal_fetch", "key": key_dict, "command_id": command.command_id})
        with self._lock:
            self._calls[key] = command
            while len(self._calls) > CALLS_KEPT:
                del self._calls[next(iter(self._calls))]
            final = command.done.is_set() and command.result is not None
            if final:
                command.consumed.add(key)
                self._refresh_notice(command)
        if final:
            return {**command.result, **command.tail()}
        data, dropped = command.take_unseen()
        text, truncated = output_tail(data)
        stopping = self._stop_surface(command)
        return {"status": stopping["state"] if stopping else "running", "command_id": command.command_id,
                "command": command.command, "log_path": str(command.log_path),
                "elapsed_seconds": round(time.monotonic() - command.started, 3),
                "output_tail": text, "output_tail_truncated": truncated or dropped, "detail": RUNNING_DETAIL,
                **({"stop": stopping["stop"]} if stopping else {}), **command.raw_fields()}

    def _await(self, command: _Command, deadline: float, key: tuple) -> dict[str, Any]:
        wakeup = threading.Event()
        with self._lock:
            command.waiters.add(key)
            self._wakeups[key] = wakeup
            self._calls[key] = command
            while len(self._calls) > CALLS_KEPT:
                del self._calls[next(iter(self._calls))]
        final = False
        try:
            # p27-polish-01: woken at once by the command's end, the end of this call's worker session (no one can
            # get its result) or close; not only at its deadline. A call the bridge answered itself
            # (terminal_wait_abandoned) still waits: the backend answers it as before.
            while not command.done.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stop.is_set() or self._gone_now(key):
                    break
                wakeup.wait(min(remaining, 1.0))
                wakeup.clear()
        finally:
            with self._lock:
                command.waiters.discard(key)
                if self._wakeups.get(key) is wakeup:
                    del self._wakeups[key]
                final = command.done.is_set() and command.result is not None
                if final:
                    command.consumed.add(key)
                elif key in self._abandoned:
                    pass  # its result reaches nobody: the check, its window and the unseen output stay as they are
                else:  # the call saw the output so far: the next check counts from now
                    command.check_base = self._clock()
                    command.take_since()
                    command.take_unseen()  # the running result below returns the output so far
                    self._drop_check(command, "superseded")
                self._refresh_notice(command)
        if final:
            return {**command.result, **command.tail()}
        return {"status": "running", "command_id": command.command_id, "command": command.command,
                "log_path": str(command.log_path), "elapsed_seconds": round(time.monotonic() - command.started, 3),
                **command.tail(), "detail": RUNNING_DETAIL, **command.raw_fields()}

    # -- C-D68 (8): the bridge's abandon signal ----------------------------------------------
    def abandon(self, role: ActorRole | str, request: Mapping[str, Any]) -> dict[str, Any]:
        """``terminal_wait_abandoned``: the bridge answered a terminal call itself (abort or its own timeout).

        That call no longer counts as having received the command's result, so
        the completion notice is sent (once) when no other call got it. A signal
        that arrives before the call registered still counts.
        """
        parsed = HandoffService._parse(role, request)
        if isinstance(parsed, dict):
            return parsed
        if parsed.role not in (ActorRole.WORKER, ActorRole.MANAGER):
            return rejected("tool_not_allowed_for_role")
        args = parsed.args
        original = args.get("tool_call_id") if isinstance(args, dict) else None
        if (not isinstance(args, dict) or set(args) != {"tool_call_id"} or not isinstance(original, str)
                or not 0 < len(original) <= 256):
            return rejected("invalid_arguments", errors=["tool_call_id: the id of the terminal call that stopped "
                                                         "waiting (1-256 characters)"])
        self._mark_abandoned((parsed.role.value, parsed.session_id, parsed.generation, original),
                             "terminal_wait_abandoned")
        return {"status": "recorded"}

    def undelivered(self, role: ActorRole | str, request: Mapping[str, Any]) -> None:
        """The bridge server could not write this ``terminal`` call's result (p27-cd68-fix-01 P2-1)."""
        parsed = HandoffService._parse(role, request)
        if isinstance(parsed, dict) or parsed.role not in (ActorRole.WORKER, ActorRole.MANAGER):
            return
        self._mark_abandoned(parsed.key, "terminal_result_undelivered")

    def peer_gone(self, role: ActorRole | str, session_id: str, generation: int) -> None:
        """The bridge connection of a session ended (closed or replaced; review-02 P3 (3)).

        Its waiting ``terminal`` calls can no longer get a result: they are
        dropped as abandoned, so checks resume and the completion notice is sent.
        """
        role_value = getattr(role, "value", role)
        if role_value not in (ActorRole.WORKER.value, ActorRole.MANAGER.value):
            return
        with self._lock:
            keys = [key for key, command in self._calls.items()
                    if key[:3] == (role_value, session_id, generation) and key in command.waiters]
        if keys:
            self._journal({"type": "terminal_peer_gone", "session_id": session_id, "generation": generation,
                           "calls": len(keys)})
        for key in keys:
            with self._lock:
                self._gone[key] = None
                while len(self._gone) > CALLS_KEPT:
                    del self._gone[next(iter(self._gone))]
            self._mark_abandoned(key, "terminal_wait_abandoned")
            with self._lock:
                wakeup = self._wakeups.get(key)
                if wakeup is not None:
                    wakeup.set()  # its waiting call stops now (p27-polish-01)

    def host_operator(self) -> str | None:
        """``worker`` while the worker's terminal command holds the host shell (smoke-01 P2), else None."""
        return self._current.owner if self._gate.owner == "terminal" and self._current is not None else None

    def _mark_abandoned(self, key: tuple, kind: str) -> None:
        with self._lock:
            self._abandoned[key] = None
            while len(self._abandoned) > CALLS_KEPT:
                del self._abandoned[next(iter(self._abandoned))]
            command = self._calls.get(key)
            if command is not None:
                self._refresh_notice(command)
        self._journal({"type": kind, "key": {"role": key[0], "session_id": key[1], "generation": key[2],
                                             "tool_call_id": key[3]},
                       "command_id": None if command is None else command.command_id})

    def _abandoned_now(self, key: tuple) -> bool:
        with self._lock:
            return key in self._abandoned

    def _gone_now(self, key: tuple) -> bool:
        with self._lock:
            return key in self._gone

    # -- C-D68 (8): checks and the completion notice ------------------------------------------
    def _waiting_now(self) -> bool:
        """Whether a live terminal call waits for the current command (no check is sent then)."""
        with self._lock:
            command = self._current
            return command is not None and self._live_waiters(command)

    def _live_waiters(self, command: _Command) -> bool:
        return any(key not in self._abandoned for key in command.waiters)

    def _notice_record(self, command: _Command, kind: str, outcome: str, **extra: Any) -> None:
        self._journal({"type": kind, "command_id": command.command_id, "outcome": outcome, "at": _now(), **extra})

    def _drop_check(self, command: _Command, outcome: str) -> None:
        """Under the service lock: forget the pending check."""
        if command.check_pending is not None:
            self._notice_record(command, "terminal_check", outcome, notice_id=command.check_pending)
            command.check_pending = None

    def _refresh_notice(self, command: _Command) -> None:
        """Under the service lock: is the completion notice needed (the command ended, no live call got it)?"""
        if not command.done.is_set() or command.result is None or command.notice not in ("none", "not_needed",
                                                                                          "pending"):
            return
        live = any(key not in self._abandoned for key in command.waiters | command.consumed)
        if not live and command.notice != "pending":
            command.notice = "pending"
            command.notice_id = command.notice_id or str(uuid4())
            command.notice_due = self._clock()
            if command not in self._noticing:
                self._noticing.append(command)
            self._notice_record(command, "terminal_notice", "pending", notice_id=command.notice_id)
            self._wake.set()
        elif live and command.notice != "not_needed":
            command.notice = "not_needed"
            self._notice_record(command, "terminal_notice", "not_needed")

    def _notifier_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._tick_interval)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.tick()
            except Exception:
                pass  # the next tick tries again; the command itself is never affected

    def summary_command_active(self, command_id: str) -> bool:
        with self._lock:
            return (self._current is not None and self._current.command_id == command_id
                    and not self._current.done.is_set())

    def summary_priority(self) -> bool:
        """Cheap readback of existing end notices and due60 checks."""
        with self._lock:
            current = self._current
            return (any(item.notice in ("pending", "sending") for item in self._noticing)
                    or (current is not None and not current.done.is_set()
                        and (current.check_pending is not None
                             or self._clock() >= current.check_base + self._check_interval)))

    def tick(self) -> None:
        """One notifier step: pending completion notices, then the running command's check."""
        if self._notify is None:
            return
        with self._tick_lock:
            now = self._clock()
            paused = self._paused_now()
            with self._lock:
                self._noticing = [item for item in self._noticing if item.notice in ("pending", "sending")]
                noticing = list(self._noticing)
                current = self._current
            for command in noticing:
                self._notice_step(command, now, paused)
            if current is not None and not current.done.is_set():
                self._check_step(current, now, paused)

    def _send(self, notice: Mapping[str, Any], notify: Callable[[Mapping[str, Any]], str] | None = None,
              *, command: _Command | None = None) -> str:
        if command and command.access:
            notice = dict(notice, shell_id=command.access.shell_id, task_id=command.task_id,
                          run_id=getattr(command.access.task, "run_id", None))
        try:
            outcome = (notify or self._notify)(notice)  # type: ignore[misc]
        except Exception:
            return "unknown"  # it may have reached the worker: never resent
        return outcome if outcome in ("delivered", "deferred", "not_connected", "paused", "unknown",
                                      "rejected") else "unknown"

    def _check_step(self, command: _Command, now: float, paused: bool) -> None:
        with self._lock:
            if command.done.is_set() or self._live_waiters(command):
                return  # a waiting call sees the output itself
            if now >= command.check_base + self._check_interval:
                command.check_base = now
                if paused:
                    self._drop_check(command, "skipped_paused")
                    self._notice_record(command, "terminal_check", "skipped_paused")
                    return
                if command.check_pending is None:
                    command.check_pending, command.check_coalesced = str(uuid4()), 0
                    command.check_retry_at, command.check_deferred_logged = now, False
                else:  # the worker is still busy: one pending check, the latest
                    command.check_coalesced += 1
                    self._notice_record(command, "terminal_check", "merged", notice_id=command.check_pending,
                                        coalesced_count=command.check_coalesced)
            if command.check_pending is None or now < command.check_retry_at:
                return
            if paused:
                self._drop_check(command, "skipped_paused")
                return
            notice_id, coalesced = command.check_pending, command.check_coalesced
        data, dropped = command.take_since()
        text, truncated = output_tail(data)
        notice = {"notice_id": notice_id, "type": "terminal_check", "command_id": command.command_id,
                  "command": command.command, "cwd": command.cwd, "task_id": command.task_id, "state": "running",
                  "exit_code": None, "elapsed_seconds": round(time.monotonic() - command.started, 1),
                  "new_output": text, "new_output_truncated": truncated or dropped,
                  "log_path": str(command.log_path), "coalesced_count": coalesced,
                  "instruction": CHECK_INSTRUCTION, **command.raw_fields()}
        outcome = self._send(notice, self._notify_manager if command.owner == "manager" else None, command=command)
        with self._lock:
            if outcome != "delivered" and outcome != "unknown":
                command.put_back_since(data, dropped)
            if command.check_pending != notice_id:
                return  # ended or superseded meanwhile
            if outcome in ("deferred", "not_connected"):
                command.check_retry_at = now + self._notice_retry
                if not command.check_deferred_logged:
                    command.check_deferred_logged = True
                    self._notice_record(command, "terminal_check", "deferred", notice_id=notice_id,
                                        reason=outcome)
                return
            command.check_pending = None
            self._notice_record(command, "terminal_check", {"delivered": "sent"}.get(outcome, outcome),
                                notice_id=notice_id, coalesced_count=coalesced, new_output_bytes=len(data))

    def _notice_step(self, command: _Command, now: float, paused: bool) -> None:
        with self._lock:
            if command.notice != "pending" or now < command.notice_due:
                return
            if paused:
                if "held_paused" not in command.notice_logged:
                    command.notice_logged.add("held_paused")
                    self._notice_record(command, "terminal_notice", "held_paused", notice_id=command.notice_id)
                return
            command.notice = "sending"
        result = command.result or {}
        target = self._target(command)
        if target == "manager" and command.owner == "worker":  # p27-cd70-02 Q3: the worker session that started it is gone
            notice = {"notice_id": command.notice_id, "type": "worker_terminal_done", "command_id": command.command_id,
                      "command": shown_command(command.command), "task_id": command.task_id,
                      "status": result.get("status"), "exit_code": result.get("exit_code"),
                      "signal": result.get("signal"), "log_path": str(command.log_path),
                      "duration_seconds": result.get("duration_seconds"), "instruction": MANAGER_DONE_INSTRUCTION,
                      **command.raw_fields(), **{key: result[key] for key in STOP_MARKS if key in result}}
            outcome = self._send(notice, self._notify_manager, command=command)
        else:
            notice = {"notice_id": command.notice_id, "type": "terminal_done", "command_id": command.command_id,
                      "command": command.command, "cwd": command.cwd, "task_id": command.task_id,
                      "status": result.get("status"), "exit_code": result.get("exit_code"),
                      "signal": result.get("signal"), "reason": result.get("reason"), **command.tail(),
                      "log_path": str(command.log_path), "duration_seconds": result.get("duration_seconds"),
                      "instruction": DONE_INSTRUCTION,
                      **command.raw_fields(), **{key: result[key] for key in STOP_MARKS if key in result}}
            outcome = self._send(notice, self._notify_manager if command.owner == "manager" else None,
                                 command=command)
        with self._lock:
            if outcome in ("deferred", "not_connected", "paused"):
                command.notice = "pending"
                command.notice_due = now + self._notice_retry
                state = "held_paused" if outcome == "paused" else "deferred"
                if state not in command.notice_logged:
                    command.notice_logged.add(state)
                    self._notice_record(command, "terminal_notice", state, notice_id=command.notice_id,
                                        reason=outcome)
                self._refresh_notice(command)  # a call may have got the result meanwhile
                return
            command.notice = {"delivered": "sent"}.get(outcome, outcome)
            self._notice_record(command, "terminal_notice", command.notice, notice_id=command.notice_id,
                                target=target)

    def _target(self, command: _Command) -> str:
        """``worker`` (as before) or ``manager`` for a command of a previous worker session (p27-cd70-02 Q3)."""
        if command.owner == "manager":
            return "manager"
        if self._done_target is None or self._notify_manager is None:
            return "worker"
        try:
            target = self._done_target({"session_id": command.key.get("session_id"),
                                        "generation": command.key.get("generation"), "task_id": command.task_id})
        except Exception:
            return "worker"
        return "manager" if target == "manager" else "worker"

    # -- starting a command -------------------------------------------------------------
    def _start(self, text: str, key_dict: dict[str, Any], task: str | None,
               key: tuple = (), *, access: HostAccess | None = None,
                        after_cancel_of: str | None = None) -> _Command | dict[str, Any]:
        with self._lock:
            current = self._current
            if self._starting or (current is not None and not current.done.is_set()):
                running = current if current is not None and not current.done.is_set() else None
                extra = {} if running is None else {"command_id": running.command_id, "command": running.command,
                                                     "log_path": str(running.log_path)}
                return self._refuse(key_dict, "terminal_command_running", "terminal_command_running",
                                    "One command at a time: do not start another until Workbench notifies you that it ended.",
                                    **extra)
            self._starting = True
        try:
            return self._start_unlocked(text, key_dict, task, key, access=access, after_cancel_of=after_cancel_of)
        finally:
            with self._lock:
                self._starting = False

    def _paused_now(self) -> bool:
        try:
            return self._paused() is not False
        except Exception:
            return True  # an unknown pause state holds

    def _held_now(self, role: str) -> str | None:
        try:
            reason = self._hold(ActorRole(role))
        except Exception:
            return "hold_unknown"
        return reason if isinstance(reason, str) and reason else None

    def _start_unlocked(self, text: str, key_dict: dict[str, Any], task: str | None,
                        key: tuple = (), *, access: HostAccess | None = None,
                        after_cancel_of: str | None = None) -> _Command | dict[str, Any]:
        if self._abandoned_now(key):  # P3-4: the bridge already answered this call: nothing is typed
            self._journal({"type": "terminal_aborted", "key": key_dict, "stage": "before_start"})
            return {"status": "aborted", "reason": "call_abandoned", "detail": ABORTED_DETAIL}
        if self._paused_now():
            return self._refuse(key_dict, "paused", "paused", PAUSED_DETAIL)
        hold = self._held_now(key_dict.get("role", "worker"))
        if hold is not None:
            return self._refuse(key_dict, "held", hold, HELD_DETAIL)
        busy = self._gate.acquire("terminal", self._activity)
        if busy is not None:
            return self._refuse(key_dict, "host_terminal_busy", _busy_reason(busy), BUSY_DETAIL)
        port = None
        handed_over = False
        try:
            try:
                port = self._host_shell()
            except Exception:
                port = None
            if port is None:
                return self._refuse(key_dict, "host_terminal_busy", "host terminal is not running", BUSY_DETAIL)
            executable = getattr(getattr(port, "choice", None), "executable", None)
            executable = executable if isinstance(executable, str) and executable else _UNKNOWN_SHELL
            # C-D69 (6)(c) (replaces the (5)(b) refusal): too long for one request -> run from a script file
            spill = command_request_bytes(executable, text) > RUN_REQUEST_MAX
            try:
                reason = port.busy() or port.hold(HOLD_REASON)
            except Exception as exc:
                reason = f"host shell state unknown ({type(exc).__name__})"
            if reason is not None:
                return self._refuse(key_dict, "host_terminal_busy", str(reason), BUSY_DETAIL)
            refusal = self._recheck_after_hold(port, key_dict)
            if refusal is not None:
                return refusal
            command = self._new_command(text, key_dict, task, spill=spill)
            if isinstance(command, dict):
                port.release_hold(HOLD_REASON)
                return command
            command.access = access
            command.after_cancel_of = after_cancel_of
            try:
                self._dispatch(port, command, key)
            except _CallAbandoned:
                return self._abort_before_submit(port, command, key_dict)
            except Exception as exc:
                return self._fail_start(port, command, key_dict, exc)
            port.release_hold(HOLD_REASON)
            with self._lock:
                self._current = command
            self._record_started(port, command, key_dict, task)
            thread = threading.Thread(target=self._follow, args=(port, command), daemon=True,
                                      name=f"terminal-{command.command_id[:8]}")
            self._threads = [item for item in self._threads if item.is_alive()] + [thread]
            handed_over = True
            thread.start()
            return command
        finally:
            if not handed_over:
                if port is not None:
                    try:
                        port.detach()
                    except Exception:
                        pass
                self._gate.release("terminal")

    def _recheck_after_hold(self, port: Any, key_dict: dict[str, Any]) -> dict[str, Any] | None:
        if self._paused_now():  # a pause between the first check and the hold: nothing typed
            port.release_hold(HOLD_REASON)
            return self._refuse(key_dict, "paused", "paused", PAUSED_DETAIL)
        hold = self._held_now(key_dict.get("role", "worker"))
        if hold is not None:
            port.release_hold(HOLD_REASON)
            return self._refuse(key_dict, "held", hold, HELD_DETAIL)
        return None

    def _abort_before_submit(self, port: Any, command: _Command, key_dict: dict[str, Any]) -> dict[str, Any]:
        # the hold stays until the shell is back: the user cannot type a handoff of their own meanwhile
        requested = self._give_back(port, after_failure=True)
        returned = self._returned_state(port, retake=command.handoff_typed and not requested)
        port.release_hold(HOLD_REASON)
        _drop_unrun_files(command)  # nothing ran: no empty log (review-02 P3 (2)) or unused script is left
        self._journal({"type": "terminal_aborted", "key": key_dict, "stage": "before_submit",
                       "command_id": command.command_id, "returned_to_user": _is_returned(returned)})
        return {"status": "aborted", "reason": "call_abandoned", "command_id": command.command_id,
                "detail": ABORTED_DETAIL}

    def _fail_start(self, port: Any, command: _Command, key_dict: dict[str, Any],
                    exc: Exception) -> dict[str, Any]:
        error = f"{type(exc).__name__}: {exc}"[:300]
        requested = self._give_back(port, after_failure=True)
        # C-D69 (5)(a): the result says what the shell really is now (never a claimed return); a control
        # wait that comes late (wb-handoff typed, claim failed) is still given back, under the hold
        returned = self._returned_state(port, retake=command.handoff_typed and not requested)
        port.release_hold(HOLD_REASON)
        # p27-polish-01: no output is ever collected for it, so its log stays empty and unreferenced; a
        # script the shell may already have been handed (the submit itself failed) stays
        _drop_unrun_files(command, keep_script=command.submitting)
        self._journal({"type": "terminal_start_failed", "command_id": command.command_id,
                       "key": key_dict, "reason": error, "cwd": command.cwd or None,
                       "returned_to_user": _is_returned(returned), "host_terminal": returned})
        detail = (START_FAILED_DETAIL if _is_returned(returned) else START_FAILED_UNCONFIRMED.format(
            owner=returned["input_owner"] or "unknown", mode=returned["parent_mode"] or "unknown"))
        return {"status": "start_failed", "reason": error, "command_id": command.command_id,
                "detail": detail, "host_terminal": returned}

    def _record_started(self, port: Any, command: _Command, key_dict: dict[str, Any], task: str | None) -> None:
        # registered before the start is journaled: a stop asked for an id the journal already shows started
        # must find it here, or it would read as a previous backend's command
        self._register_stop_target(command, port)
        started = {"type": "terminal_started", "owner": command.owner, "command_id": command.command_id, "key": key_dict,
                   "task_id": task, "command": command.command, "cwd": command.cwd,
                   "started_at": command.started_at, "log_path": str(command.log_path),
                   **command.raw_fields()}
        if command.script_path is not None:
            started["script_path"] = str(command.script_path)
        if command.after_cancel_of is not None:
            started["after_cancel_of"] = command.after_cancel_of
        confirmed = self._journal(started, bound_revision=command.summary_revision)
        command.summary_started = confirmed is not None
        self._configure_summary_capture(command)
        self._remember_run(command)

    def _new_command(self, text: str, key_dict: dict[str, Any], task: str | None, *,
                     spill: bool = False) -> _Command | dict[str, Any]:
        command_id = str(uuid4())
        segmented_raw_port = (self._segmented_raw_port_factory() if self._segmented_raw_port_factory
                              else self._segmented_raw_port)
        revision = None
        if segmented_raw_port is not None and task is not None:
            try:
                active = self._active_task()
                if active is None or getattr(active, "task_id", None) != task:
                    raise ValueError("active Task changed before command preparation")
                revision = getattr(active, "revision", None)
                if type(revision) is not int or revision < 1:
                    raise ValueError("active Task revision unavailable")
            except Exception:
                return self._refuse(key_dict, "rejected", "source_identity_unavailable",
                                    "The active Task source identity could not be verified; nothing was run.")
        try:
            self._log_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if segmented_raw_port is not None:
                log_path, raw_descriptor = segmented_raw_port.prepare_command(
                    self._log_root, command_id, task_id=task, revision=revision)
            else:
                log_path = self._log_root / f"{command_id}.log"
                os.close(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
        except (OSError, ValueError) as exc:  # no durable log or descriptor: nothing is run
            return self._refuse(key_dict, "rejected", "log_unavailable",
                                f"The command log could not be created ({type(exc).__name__}); nothing was run.")
        command = _Command(command_id, text, key_dict, task, log_path)
        if self._repository_factory is not None and task is not None and revision is None:
            try:
                active = self._active_task()
                if active is not None and active.task_id == task and type(active.revision) is int and active.revision > 0:
                    revision = active.revision
            except Exception:
                pass  # capture fails closed; summary metadata never cancels the core command
        command.summary_revision = revision
        if segmented_raw_port is not None:
            command.segmented_raw_port = segmented_raw_port
            command.raw_descriptor = raw_descriptor
        if spill:  # C-D69 (6)(c): next to its log (same 0700 directory, kept and removed with it), 0600
            script = self._log_root / f"{command_id}.sh"
            try:
                fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(text if text.endswith("\n") else text + "\n")
            except OSError as exc:
                try:
                    log_path.unlink()
                except OSError:
                    pass
                return self._refuse(key_dict, "rejected", "script_unavailable",
                                    f"The command is too long for one host shell request and its script file "
                                    f"could not be written ({type(exc).__name__}); nothing was run.")
            command.script_path = script
        return command

    def _remember_run(self, command: _Command) -> None:
        if command.task_id is None:
            return
        entry = _run_entry(command.command, str(command.log_path),
                           None if command.script_path is None else str(command.script_path),
                           command.raw_fields(), command.command_id)
        with self._runs_lock:
            held = self._task_runs.pop(command.task_id, None) or _TaskRuns()
            held.runs.append((command.command_id, entry))
            if len(held.runs) > RUNS_KEPT:
                held.omitted += len(held.runs) - RUNS_KEPT
                held.runs = held.runs[-RUNS_KEPT:]
            self._task_runs[command.task_id] = held  # the most recent Task last
            while len(self._task_runs) > TASKS_KEPT:
                self._task_runs.pop(next(iter(self._task_runs)))

    def _finish_run(self, command: _Command, result: Mapping[str, Any]) -> None:
        """The command ended: its light record takes the result (the output buffers are not kept)."""
        if command.task_id is None:
            return
        with self._runs_lock:
            held = self._task_runs.get(command.task_id)
            for command_id, entry in reversed(held.runs if held is not None else ()):
                if command_id == command.command_id:
                    entry.update(status=result.get("status") or "unknown", exit_code=result.get("exit_code"),
                                 signal=result.get("signal"), duration_seconds=result.get("duration_seconds"),
                                 **{key: result[key] for key in STOP_MARKS if key in result})
                    entry.update(command.raw_fields())
                    break

    def _journal_runs(self, task_id: str) -> list[tuple[str, dict[str, Any]]] | None:
        """The Task's runs as the terminal journal holds them (start order), or None when it cannot be read."""
        reader = getattr(getattr(self, "_handoffs", None), "read_records", None)
        if reader is None:
            return None
        try:
            records = reader(("terminal_started", "terminal_ended"))
        except Exception:
            return None
        with self._lock:
            current = None if self._current is None else self._current.command_id
        runs: dict[str, dict[str, Any]] = {}
        ends: dict[str, dict[str, Any]] = {}
        for record in records:
            command_id = record.get("command_id")
            if not isinstance(command_id, str):
                continue
            if record.get("type") == "terminal_ended":
                ends[command_id] = record
            elif record.get("task_id") == task_id and isinstance(record.get("command"), str):
                runs.setdefault(command_id, record)
        listed = []
        for command_id, started in runs.items():
            ended = ends.get(command_id)
            result = ({"status": ended.get("status"), "exit_code": ended.get("exit_code"),
                       "signal": ended.get("signal"), "duration_seconds": ended.get("duration_seconds")}
                      if ended is not None else {"status": "running" if command_id == current else "unknown"})
            for key in ("log_format", "raw_log_ref", "read_command", "raw_source_status", "raw_source_error",
                        *STOP_MARKS):
                if ended is not None and key in ended:
                    result[key] = ended[key]
                elif key in started:
                    result[key] = started[key]
            script = started.get("script_path")
            listed.append((command_id, _run_entry(started["command"], str(started.get("log_path") or ""),
                                                  script if isinstance(script, str) else None, result,
                                                  command_id)))
        return listed

    def runs_for_task(self, task_id: str) -> CommandRuns:
        """C-D69 (6)(d): the commands run for ``task_id`` (as journaled), for the worker's done report.

        The terminal journal is the record: runs this process did not see (before a backend restart) are rebuilt
        from it, and the in-memory light records give the live status. The last ``RUNS_KEPT`` are listed; the
        ``notes`` say when older runs are omitted, runs were rebuilt, or the journal could not be read.
        """
        with self._runs_lock:
            held = self._task_runs.get(task_id)
            memory = [(command_id, dict(entry)) for command_id, entry in (held.runs if held is not None else ())]
            dropped = held.omitted if held is not None else 0
        journal = self._journal_runs(task_id)
        notes: list[str] = []
        if journal is None:
            runs, omitted = memory, dropped
            notes.append("The terminal journal could not be read back, so this list is what this backend process "
                         "recorded and may be incomplete or empty; it does not show that nothing ran.")
        else:
            seen = {command_id for command_id, _ in memory}
            live = dict(memory)
            runs = [(command_id, live.get(command_id, entry)) for command_id, entry in journal]
            known = {command_id for command_id, _ in journal}
            runs += [item for item in memory if item[0] not in known]  # journal write failed: the process knows it
            omitted = 0
            if any(command_id not in seen for command_id, _ in journal):
                notes.append("Runs from before a backend restart were rebuilt from the terminal journal; a "
                             "command that was still running at the restart shows status unknown.")
        if len(runs) > RUNS_KEPT:
            omitted += len(runs) - RUNS_KEPT
            runs = runs[-RUNS_KEPT:]
        if omitted:
            notes.append(f"{omitted} older runs omitted: only the last {RUNS_KEPT} runs of the Task are listed "
                         "(their logs are in the terminal log directory).")
        return CommandRuns((entry for _, entry in runs), notes)

    def _dispatch(self, port: Any, command: _Command, key: tuple = ()) -> None:
        """The experiment start's managed dispatch for one command (input is held by the caller).

        The command runs where the user's shell is (C-D68 (7)): no directory is
        typed; the child inherits the parent's cwd, read from /proc.
        """
        where = port.cwd()
        if where is None:
            raise RuntimeError("host shell directory unknown; no command sent")
        command.cwd = where
        if self._abandoned_now(key):
            raise _CallAbandoned
        access = command.access
        with access.transmission(port) if access else nullcontext():
            command.handoff_typed = True
            port.send_user(b"wb-handoff\n")
        deadline = time.monotonic() + PREPARE_WAIT
        while True:
            state = port.poll(0.02)
            if time.monotonic() >= deadline:
                raise RuntimeError("host shell control wait timed out; no command sent")
            if state["parent_mode"] == "control_wait":
                break
            port.display_bytes()
        port.claim_manager()
        port.display_bytes()
        state = port.snapshot()
        approval = sha256(json.dumps({"terminal": command.command_id, "command": command.command},
                                     sort_keys=True).encode()).hexdigest()
        control = {"portVersion": 2, "kind": "ShellControl", "payload": {
            "parentPid": state["parent_pid"], "generation": state["generation"],
            "ownerEpoch": state["owner_epoch"], "requestId": command.command_id,
            "approvalHash": approval, "phase": "accepted"}}
        if self._paused_now():
            raise RuntimeError("paused before the command was sent")
        if self._held_now(command.owner) is not None:
            raise RuntimeError("held before the command was sent")
        if port.cwd() != command.cwd:  # input was held: only a moved or replaced shell gets here
            raise RuntimeError("host shell directory changed before the command was sent; no command sent")
        if self._abandoned_now(key):  # the last point before the command is typed
            raise _CallAbandoned
        command.started, command.started_at = time.monotonic(), _now()
        command.check_base = self._clock()
        executable = getattr(getattr(port, "choice", None), "executable", None)
        if not isinstance(executable, str) or not executable:
            raise RuntimeError("host shell executable unknown; no command sent")
        if command.script_path is not None:  # C-D69 (6)(c): `<shell> <file>`, shown by its first line
            shown = spill_shown(executable, command.command, command.script_path)
            command.echo = f"[{command.owner}] $ {shown}\n".encode().replace(b"\n", b"\r\n")
            argv = [executable, "-c", SPILL_SCRIPT, executable, shown, str(command.script_path)]
        else:
            command.echo = f"[{command.owner}] $ {command.command}\n".encode().replace(b"\n", b"\r\n")
            argv = [executable, "-c", ECHO_SCRIPT, executable, command.command]
        if command.owner == "manager":
            argv[2] = argv[2].replace("[worker]", "[manager]")
        automation = dict(self._automation())
        with access.transmission(port) if access else nullcontext():
            command.submitting = True  # the shell may have received the command
            port.submit(control, argv, automation)

    # -- following a command ----------------------------------------------------------------
    def _follow(self, port: Any, command: _Command) -> None:
        try:
            self._follow_to_end(port, command)
        finally:
            self._report_stop_end(command)  # also when following failed: the stop registry never keeps a dead entry

    def _follow_to_end(self, port: Any, command: _Command) -> None:
        result: dict[str, Any]
        try:
            result = self._collect(port, command)
        except Exception as exc:  # replaced, exited or unreadable shell: no exit is claimed
            command.write(_safe_drain(port))
            result = {"status": "unknown", "reason": f"{type(exc).__name__}: {exc}"[:300]}
        try:
            if result["status"] == "exited":
                self._give_back(port)
        finally:
            try:
                port.detach()
            except Exception:
                pass
            self._gate.release("terminal")
        duration = round(time.monotonic() - command.started, 3)
        result.update({"command_id": command.command_id, "command": command.command, "cwd": command.cwd,
                       "log_path": str(command.log_path), "duration_seconds": duration,
                       **command.raw_fields()})
        if command.script_path is not None:
            result["script_path"] = str(command.script_path)
        if command.log_truncated:
            result["log_truncated"] = True
        if command.log_error is not None:
            result["log_error"] = command.log_error
        result.update(self._stop_marks(command))
        self._journal({"type": "terminal_ended", "command_id": command.command_id, "owner": command.owner, "status": result["status"],
                       "exit_code": result.get("exit_code"), "signal": result.get("signal"),
                       "reason": result.get("reason"), "started_at": command.started_at, "ended_at": _now(),
                       "duration_seconds": duration, "log_path": str(command.log_path),
                       "log_bytes": command.log_bytes, "log_truncated": command.log_truncated,
                       "cwd": command.cwd, **command.raw_fields(),
                       **{key: result[key] for key in STOP_MARKS if key in result}})
        self._finish_run(command, result)
        command.result = result
        command.done.set()
        with self._lock:
            for key in command.waiters:
                wakeup = self._wakeups.get(key)
                if wakeup is not None:
                    wakeup.set()
            self._drop_check(command, "superseded")  # the completion notice replaces it
            self._refresh_notice(command)

    def _stop_marks(self, command: _Command) -> dict[str, str]:
        """``stopped_by``/``stop_signal`` when a stop signalled this command, else nothing (a service fault: nothing)."""
        return stop_marks(self._command_stop, command.command_id)

    def _register_stop_target(self, command: _Command, port: Any) -> None:
        """Offer the command to the stop service: its run identity is read through the port that runs it."""
        command.port = port
        task_id = command.task_id  # a plain value: what an ended command's target keeps must not hold the command
        command.stop_registered = register_target(self._command_stop, StopTarget(
            command.command_id, command.owner, "terminal", task_id, identity=lambda: command.port.run_identity(),
            forbidden=self._stop_forbidden, task_status=lambda: self._status_of(task_id)))

    def _status_of(self, task_id: str | None) -> str | None:
        if task_id is None or self._task_status is None:
            return None
        return self._task_status(task_id)

    def _report_stop_end(self, command: _Command) -> None:
        """The owner observed the end: the stop service learns the final result (after every completion step).

        Only for a command it holds: one whose registration failed is answered ``registration_failed`` by the service,
        and a report would make it read as ended."""
        if not command.stop_registered:
            return
        report_ended(self._command_stop, command.command_id,
                     command.result or {"status": "unknown", "reason": "owner_follow_failed"})

    def _collect(self, port: Any, command: _Command) -> dict[str, Any]:
        while True:
            state = port.poll(self._poll)
            command.write(port.display_bytes())
            life = state["lifecycle"]
            if life["input_barrier"] and not life["input_returned"]:
                port.release_input()
                continue
            if state["phase"] == "unknown":
                return {"status": "unknown", "reason": "host shell state unknown: "
                        + ", ".join(life.get("unknown") or state.get("held_reasons") or [])}
            if life["control_returned"] and life["input_returned"] and life["lifetime"] == "ended":
                command.write(port.display_bytes())
                exit_status = life["main_exit"]
                if not isinstance(exit_status, int):
                    return {"status": "unknown", "reason": "exit status not observed"}
                if exit_status < 0:
                    return {"status": "exited", "exit_code": 128 - exit_status, "signal": -exit_status}
                return {"status": "exited", "exit_code": exit_status}
            if self._stop.is_set():
                return {"status": "unknown", "reason": "backend stopping"}

    def _give_back(self, port: Any, *, after_failure: bool = False) -> bool:
        """Return the shell to the user (``TaskFlow._give_back``); its directory was never changed.

        True when the takeover was requested now."""
        try:
            state = port.snapshot()
            life = state.get("lifecycle") or {}
            returned = (not life.get("unknown") and life.get("lifetime") == "ended"
                        and life.get("input_returned") and life.get("control_returned"))
            idle_wait = (life.get("request_id") is None and after_failure
                         and state.get("parent_mode") == "control_wait")  # wb-handoff typed, never claimed
            if (state.get("input_owner") == "manager" and (life.get("request_id") is None or returned)) or idle_wait:
                port.request_takeover()
                return True
        except Exception:
            pass
        return False


    @staticmethod
    def _returned_state(port: Any, *, retake: bool = False) -> dict[str, Any]:
        """``{input_owner, parent_mode}`` once the shell is back at the user's prompt, else the last state seen
        within ``PREPARE_WAIT`` (``RETURN_WAIT`` with ``retake``); ``None`` values when it cannot be read.

        ``retake`` (Workbench typed wb-handoff, its input still held): a control wait that shows up late with no
        request is given back once more (p27-cd69-stuck review/test P3). A user's own handoff never gets here.
        """
        deadline = time.monotonic() + (RETURN_WAIT if retake else PREPARE_WAIT)
        seen: dict[str, Any] = {"input_owner": None, "parent_mode": None}
        retaken = False
        while True:
            try:
                state = port.poll(0.02)
                seen = {"input_owner": state.get("input_owner"), "parent_mode": state.get("parent_mode")}
                life = state.get("lifecycle")
                if (retake and not retaken and seen["parent_mode"] == "control_wait"
                        and isinstance(life, Mapping) and life.get("request_id") is None):
                    retaken = True
                    port.request_takeover()
            except Exception:
                return seen
            if _is_returned(seen) or time.monotonic() >= deadline:
                return seen


def _is_returned(state: Mapping[str, Any]) -> bool:
    return state.get("input_owner") == "user" and state.get("parent_mode") == "manual_prompt"


def _busy_reason(owner: str) -> str:
    return {"experiment": "an experiment run uses the host terminal",
            "terminal": "a terminal command is starting"}.get(owner, owner)


def _safe_drain(port: Any) -> bytes:
    try:
        return port.display_bytes()
    except Exception:
        return b""


def _journal_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """The result as journaled: no output (only the log file has it)."""
    return {name: value for name, value in result.items() if name not in ("output_tail", "detail")}
