"""Version 1 backend<->UI contract over a private Unix stream socket.

This contract is separate from :mod:`workbench.contracts.v1` and ``ports_v2``;
it reuses their :class:`~workbench.contracts.v1.PaneId` and
:class:`~workbench.contracts.v1.DisplayChunk` unchanged.

Framing
-------
Every frame is ``MAGIC(4) | header_len(u32 BE) | payload_len(u32 BE) | header |
payload``. The header is a UTF-8 JSON object carrying ``"v"`` (the negotiated
contract version) and ``"type"``. The payload carries raw bytes only: PTY
display bytes on ``display`` frames and user bytes on ``input``/``paste``
frames. Raw PTY bytes are never embedded in JSON.

Limits: headers are at most :data:`MAX_HEADER_BYTES`. Payloads up to
:data:`MAX_BUFFERED_PAYLOAD_BYTES` are read into memory; larger payloads up to
:data:`MAX_DISCARD_PAYLOAD_BYTES` are consumed without being retained so that
the receiver can still answer the frame with a reason. Anything larger, a bad
magic, or an invalid header is a protocol error that closes only that
connection. Input and paste frames larger than :data:`MAX_PASTE_BYTES`, or larger
than the target pane's current free queue space, are rejected as a whole; no
prefix of such a frame is delivered.

Session
-------
The first client frame must be ``hello`` with ``versions`` (a list of integers).
The server answers ``welcome`` with the chosen version, or ``reject`` with
``version_mismatch`` and closes. After ``welcome`` every frame must carry the
negotiated ``"v"``; a mismatch is rejected and the connection is closed.
Client requests carry an ``id`` and receive one ``result`` frame, except
``stop_command``, which receives two with the same ``id``: an immediate ack and,
when the stop has finished, a ``final: true`` result (see below).

``attach`` makes the connection the single display/input client: the server
replays each pane's retained display tail (``replay: true``) and then streams
live ``display`` frames and ``state`` pushes. ``detach`` or closing the
connection ends only the attachment; it never stops the backend, a PTY, or a
running command. Focus, input ownership and control mode are backend state and
survive detach/reattach.

``restart_pane`` (attached client, ``pane`` field) starts a new session in an
exited pane: an exited ``manager_omp``/``worker_omp`` gets a new OMP session with
its start-up command (C-D62); an exited ``host_shell`` gets a new persistent
shell started like the first one (same shell, rcfile/hooks, environment and
cwd) with input owner ``user`` and a fresh control/handoff/takeover state
(C-D63). It is refused with ``pane_alive`` for a running pane,
``restart_in_progress`` while a restart (or, for the host shell, a kill) is
still being carried out, ``backend_shutdown`` during shutdown and
``restart_failed`` when the new process cannot be spawned (the pane stays
exited). The restarted pane streams under a new ``session_id``/``generation``.
``pane_not_restartable`` is kept as a value but no pane is refused with it now.

``kill_pane`` (attached client, ``pane`` field) force-kills the host shell at
once (C-D63; the UI asks the user to confirm before sending it): the parent
shell and every process in its session (its jobs and their process groups) get
SIGHUP/SIGTERM and then SIGKILL after a bounded wait; a process that moved to
another session (``setsid``) is not signalled. It is accepted whatever the
input owner is; the result reports ``input_owner``, ``manager_owned``,
``manager_command_in_flight`` and ``manager_command`` (a manager request in
flight is closed as ``outcome: unknown``, never a success), ``exit_status``,
``signalled``, ``survivors`` and ``left_session``. Each survivor is
``{pid, reason}``: a member that refuses the signal (for example a process now
running as another user under sudo/su/pkexec) is skipped and reported with
``permission_denied`` while the others are still signalled. A ``restart_pane``
result reports the members of the old session it could not end the same way
in ``survivors``. The pane is exited afterwards
and ``restart_pane`` starts a new shell. It is refused with
``pane_not_killable`` for an OMP pane (an OMP ends through the OMP itself),
``pane_exited`` when the host shell has already exited, ``kill_in_progress``
while a host shell kill or restart is being carried out, ``kill_failed`` when
the shell cannot be proven, does not end or the kill fails with an OS error,
and ``backend_shutdown`` during shutdown. Any request whose handler fails
unexpectedly is answered with ``internal_error``; the backend keeps serving. A successful ``restart_pane`` or ``kill_pane`` result is followed by a
``state`` push.

The ``host_shell`` pane in a snapshot carries ``alive``, ``exit_status``,
``input_owner``, ``manager_command_in_flight``, ``manager_command`` (the last
manager request closed by an exit or kill), ``restart`` and ``kill`` (the last
force-kill result) next to the ``shell`` control state. ``automation_hold`` is
a reason while Workbench types an experiment run's start into the idle host shell
(user input is then refused with ``host_shell_automation``), else null.
``command`` (additive, CS-O10) is the Workbench command running in the host
terminal, ``{command_id, owner (worker|manager), label, state
(running|stopping|unknown)}``, else null: the Worker's ``terminal`` command with
or without a Task (``label`` is its first line, at most about 120 characters) or
the Manager's running experiment command (``command_id`` = its ``run_id``,
``label`` ``experiment <first 8 characters>``). A program the user started in
the shell is never listed. The UI offers ``prefix x`` only for it.
For a verified manager-owned foreground run, ``shell.takeover_target`` is
``{generation, request_id, owner_epoch}`` (Host pane generation, managed request,
input ownership epoch). The primary attachment may echo it as ``target`` on
``takeover_current`` to request and confirm that same run without forwarding
input. Success returns ``shell``; a stale or uncertain target is held. When absent,
the existing separate takeover request and confirmation remain available.

``operated_by`` (additive, C-D68) is ``"worker"`` while the worker OMP's
``terminal`` command holds the host shell (its start through its give-back),
else null; a client shows the worker as the host terminal's user then (the
shell itself is claimed on the manager side, so ``input_owner`` stays
``manager``). Experiment runs leave it null.

``stop_command`` (attached client, ``command_id`` a canonical UUID, CS-O10; the
UI asks the user to confirm and sends the id it showed) stops that Workbench
command as the user (``requested_by: user``; the same SIGINT -> SIGTERM ->
SIGKILL escalation, identity checks, idempotence and audit as the Manager's stop;
a run it ends closes as ``stopped`` with ``stopped_by: "user"``). The stop can
take about 25 s, so the server never waits for it on its loop: it answers at once
with ``{ok: true, command_id, stop: {status: "stopping"}}`` and later sends a
second ``result`` frame with the same ``id``: ``{ok: true, final: true,
command_id, stop: <the stop outcome>}``, followed by a ``state`` push.
``stop.status`` is ``exited`` (``exit_code``, ``signal``, ``signal_name``),
``unknown`` (the end was not confirmed, with ``reason``; never a success),
``already_exited``, ``not_found``, ``refused`` (``reason``, e.g. ``not_owner``),
``stopping`` (still under way when the call wait ended) or ``error``
(``internal_error`` when the handler failed, ``unencodable_outcome`` when the
outcome could not be encoded). A stale or finished ``command_id`` signals
nothing. A request is refused with ``not_attached``, ``invalid_message`` or
``queue_full`` (too many stops still in progress) as a single ``result``; a
client that left before the final misses it.

중요 로그 요약 호환 관측 (DVL-14; additive)
------------------------------------------
``important_logs.compatibility``는 마지막 실제 검사 결과의 detached 관측값이다.
``state``, ``reason``, ``lastCheckedAt``(UTC 문자열 또는 미검사 null)을 제공한다.
표시 상태는 verified, version_drift_unverified, unrelated_change_observed,
revalidation_required, protected, unavailable이며 미검사를 정상으로 표시하지 않는다.
snapshot 조회는 runtime hash·admission·verify·notice 소비·raw 활성화를 수행하지 않는다.
raw-status의 additive ``rotation``은 활성화 여부·시각·근거 UUID와 마지막 호환 관측에
따른 신규 source 정책·사유를 표시한다. 표시 조회는 live admission이나 verify를 하지 않는다.
기존 source는 시작할 때 선택한 writer를 유지하며 이 표시로 전환되지 않는다.
마지막 검사 결과는 현재 사용 가능 여부나 실행 권한이 아니다. 기존 summary 오류·지연과
다중 DB 경고는 별도로 유지한다.

Task and worker (CW-18, C-D66; additive)
----------------------------------------
The manager's ``to_worker`` is the user's standing delegation (C-D66): there is
no UI approval. (``approval_decide`` and the ``approvals`` list of p2.7h were
removed before any release; a client sending ``approval_decide`` gets
``unsupported_type``.) A snapshot carries:

- ``task``: the current Task, else the most recent one, else null:
  ``{task_id, kind, status, summary, since, active, revision, run_id,
  runs_started, retry_limit, held_reason, closed_reason, cancel_requested,
  last_result}``. ``kind`` is one of :data:`TASK_KINDS`; ``status`` one of
  :data:`TASK_STATUSES` (``dispatched`` until its run starts, ``starting``,
  ``running``, ``waiting_report`` (an experiment's judgment and report),
  ``held`` (its run needs a report or a cancel), ``cancelling`` (waits for the
  host command to exit), ``finished`` (an experiment whose report reached the
  manager; it can be re-run), ``blocked`` (the worker reported blocked),
  ``closed`` with ``closed_reason`` such as ``done``, ``cancelled``,
  ``superseded_by_new_task``). ``held_reason`` says why a start or step waits,
  e.g. ``host_terminal_busy``. ``since`` is when ``status`` last changed.
  ``host_commands`` (command-stop CS-08; additive, computed when the view is
  built and never stored): the Task's host commands that have not ended,
  ``[{command_id, kind (terminal|experiment), owner (worker|manager), state
  (running|stopping|unknown), started_at, log_path, stop (a stop summary or
  null)}]``, ``[]`` when none. A closed (cancelled) Task keeps listing a command
  that still runs: cancelling never stops a command. A command with no Task
  belongs to none. An experiment's running host command (CS-09) is listed with
  ``kind: experiment``, ``owner: manager`` and ``command_id`` = its ``run_id``
  (what ``stop_command`` takes); the experiment ``cancel_requested`` response
  carries the same ``host_commands``. A run a stop ended closes with
  ``last_result.outcome: "stopped"`` (``stopped_by``: ``manager``, or ``user``
  for the UI stop key (CS-O10); ``exit_code``, ``signal``),
  the Task ``finished``; no new status. :data:`TASK_STATUSES` is unchanged.
  The product UI shows such a Task as ``중지됨(<requester>)`` and adds the note
  ``명령 실행 중`` (a ``running`` or ``stopping`` command), ``명령 종료 미확인``
  (only ``unknown`` commands) or ``명령 확인 불가`` (``host_commands_unavailable``;
  wins over the others) to the Task line; never the id or log path.
- ``worker``: ``{state, task_id}``; ``state`` is one of :data:`WORKER_STATES`
  (``busy`` while a Task is active, then ``task_id`` names it).
- ``usage`` (CW-16, C-AC-21; additive): ``{task_id, runs_started,
  retries_used, retry_limit, review_count, model: {tokens_observed,
  tokens_estimated}, model_known}``. Counts are null without a Task / bound
  run; a model token value is an integer only when a source reported it,
  else ``"unknown"`` (never a fixed number).

Backend restart and reboot (CW-19, C-D71; additive)
--------------------------------------------------
- ``boot``: ``{boot_id, recorded_boot_id, confirmed_boot_id,
  confirmation_required, confirmed, reason, persisted}``. While
  ``confirmation_required`` is true (``reason`` ``reboot``,
  ``boot_marker_unknown``, ``boot_record_unreadable`` or ``reconcile_failed``)
  Workbench starts no automatic work; ``confirm_boot`` (the CLI
  ``confirm-boot``) needs the current ``boot_id`` and answers
  ``boot_confirmation_not_saved`` when the confirmation could not be stored
  (the hold stays). The product UI only shows the wait (C-D58).
- ``startup``: null or ``{classification, at, previous, run, probed,
  processes, outbox_lost, outbox_lost_count, survivors, survivor_stops, notice,
  notes}``. ``classification`` is ``fresh``, ``same_boot_clean_stop``,
  ``same_boot_unverified_stop``, ``same_boot_crash``, ``reboot`` or
  ``boot_unknown``. ``survivors`` are processes the previous backend left
  running: ``{survivor_id, name, pid, start_ticks, comm, stoppable, identity
  (verified|unverified), why_not, state (alive|ended|stopped|stop_unconfirmed),
  stop}``; Workbench never ends them by itself.
- ``holds``: ``[{reason, since, detail}]`` with reasons
  ``boot_confirmation_required``, ``metadata_unavailable``,
  ``model_hold:<role>``, ``shutdown_closing``.
- ``faults``: ``{metadata, record_error, model, raw_log}``: a metadata write
  failure (``{state, sources, since}``), the model state per role
  (``{state: error|ok, since, ...}``) and an experiment raw log that was not
  fully stored (``{run_id, stored_bytes, missing_bytes, cap_source,
  storage_error, text}``). Execution and observation continue in each case.

Recovery (C-D70; additive)
--------------------------
- ``recovery``: null (no watchdog) or ``{report_wait, watch}``. ``report_wait``
  is null or ``{count, reason, since}`` while worker reports to the manager
  have waited at least 30 s because the manager OMP's composer is not empty
  (``reason`` ``manager_editor_not_empty``; ``since`` is the wall-clock time
  the wait began), or, at once, while a report is queued with no manager OMP
  connected (``reason`` ``manager_session_not_connected``; it goes to the next
  manager session; with both kinds waiting this reason is reported). A client
  that does not know a ``reason`` treats it as the editor wait. It is null
  again once the reports were delivered. ``watch`` is null
  or ``{task_id, checks_sent, max_checks, stalled_notified, idle_since}`` for
  the open work Task the Workbench watchdog checks.
- A manager/worker pane's ``restart`` (and the snapshot record of restarts)
  also carries ``cause`` (``user_restart`` from ``restart_pane``,
  ``restart_worker`` from the manager's tool), ``requester`` (``user`` or
  ``manager``) and ``reason`` (the manager's text for ``restart_worker``, else
  null). A ``restart_worker`` restarts a live worker OMP; ``restart_pane``
  still restarts only an exited pane.

``pause`` (attached client, or a connection that did not attach, see below; no
fields) holds new automatic work. ``resume`` (attached client, or a connection
that did not attach, see below; ``reconciled`` boolean) resumes only with
``reconciled: true``; ``false`` is refused with ``resume_not_reconciled``. Both
answer with ``automation`` at once; the pause/resume itself finishes in the
background and the result arrives in a later ``state`` push.

A connection that did not attach may send ``pause`` and ``resume`` (HB-06; an
added permission, the contract version stays 1) only when its hello ``client``
is in :data:`NON_ATTACHED_CONTROL_CLIENTS` (``workbench-hub``) and the peer uid
the server read from the socket (``SO_PEERCRED``) at accept is the backend's
effective uid; any other non-attached connection is refused with
``not_attached`` as before. Such a request calls the same backend pause/resume
with the same result and ``reconciled`` rule, does not take the attach slot (a
UI can still attach, and an attached UI stays attached), and after a success
the attached UI, if any, gets the ``state`` push; the requesting connection
gets none. Every other request that needs attaching still does. An older
backend refuses it with ``not_attached``.

Hub requests (Task Inbox SPEC "Hub ↔ backend 요청 통로"; additive, the contract
version stays 1): ``inbox_notice``, ``task_status`` and ``cancel_task`` are
served only to a connection whose hello ``client`` is in
:data:`NON_ATTACHED_CONTROL_CLIENTS` and whose server-side peer uid is the
backend's effective uid, attached or not; ``inbox_notice`` and ``cancel_task``
(which change backend state) also need the peer pid to be the verified running
Hub process (its ``hub.json`` pid and start ticks, cached briefly). Every other
connection (an attached UI included) is refused with ``not_attached``. They never take or change the attach
slot and push no ``state``. An older backend answers ``unsupported_type``.
- ``inbox_notice{request_id, delivery_id, event, fields}`` (canonical UUIDs;
  ``event`` one of :data:`INBOX_NOTICE_EVENTS`; ``fields`` exactly
  ``{request_id (the same), seq (>= 1), title (1-200 chars), origin (object),
  state (one of :data:`INBOX_STATES`), excerpt (<= 1000 chars), hint (string
  <= 1000 chars or null)}``) -> ``{queued: true, notice_id}``.
- ``task_status{task_ids, detail}`` (1-64 distinct canonical UUIDs; ``detail``
  boolean, false when absent) -> ``tasks: [{task_id, exists, status,
  closed_reason, revision, cancel_requested_by, runs: [{run_id, status,
  exit_code, started_at, ended_at, stopped_by, log_sources: [{source_kind,
  source_id}]}], commands: [{command_id, owner, exit_code, log_path}],
  command, reports}]`` in request order; ``command`` (TI-13, additive) is the
  Task's Workbench command that has not ended, ``{command_id, owner, label,
  state (running | stopping | unknown)}``, or null; ``reports`` (``[{message_id, kind, at, text}]``,
  ``text`` <= 64 KiB) only with ``detail``; an unknown id is ``{task_id,
  exists: false}``. Read only: no model call, no bridge frame. The whole call
  has a bounded time (the backend's UI loop is not held): an id not read in
  time is ``{task_id, timeout: true}`` and the answer then carries ``timeout:
  true`` (a partial answer; ask again for those ids).
- ``cancel_task{task_id, request_id, expect: {status (one of
  :data:`TASK_STATUSES`), command_id (canonical UUID or null)}, reason (<= 1000
  chars or null)}`` -> ``{cancel ("cancelled" | "cancel_requested"), stop
  (null | {status: "stopping", command_id})}`` (a backend without it answers
  ``unsupported_type``). A Task whose status or running Workbench command is
  not ``expect`` is refused with ``task_changed`` and nothing is cancelled or
  stopped; a repeated cancel of a Task the user already cancelled answers the
  same ``cancel`` with ``stop: null`` and ``repeat: true``.

Hub shared attach (web-board-ux WBX-E1, WBX-D65; additive, the contract version stays 1)
------------------------------------------------------------------------------------
``share_attach`` (no field besides ``v``/``type``/``id``; any other is ``invalid_message``) makes the connection a
shared attachment next to the single ``attach`` (the primary, the TUI), which is unchanged. It is served only when the
hello ``client`` is in :data:`NON_ATTACHED_CONTROL_CLIENTS`, the peer uid read at accept is the backend's effective uid
and the peer pid is the verified running Hub (as ``inbox_notice``/``cancel_task``); otherwise ``not_attached`` and
nothing changes. The primary connection and a connection that is already shared get ``invalid_message`` (so does
``attach`` from a shared connection); more than four shared attachments get ``queue_full``. The answer is ``result ok``
with ``snapshot``, then each pane's replay (``replay: true``), then live display and ``state`` pushes, in the
primary's order. Display and state reach the primary and every shared attachment; each has its own outbound buffer
and one that overflows is closed alone with ``closing slow_client``. A ``stop_command`` final goes to the requester
only; the ``state`` push after it, or after a successful ``restart_pane``/``kill_pane``, reaches every attachment.
``share_detach`` -> ``{detached: true}`` ends it (``not_attached`` for a connection that is not shared).

A shared attachment may send ``input``, ``paste``, ``resize``, ``takeover_request``, ``takeover_confirm``,
``handoff``, ``restart_pane``, ``kill_pane``, ``stop_command`` and ``share_detach``, handled exactly as the
primary's (the same admit path, refusal reasons, lone Ctrl+C rule and journal; one host shell input owner per
backend, ``user`` covering the TUI and the web alike). ``focus`` and ``detach`` are ``not_attached`` (primary attach
only). Its ``resize`` must name a ``pane`` (else ``invalid_message``) and is refused with ``resize_owned_by_ui``
while a primary is attached; without one it resizes that pane (the last resize wins). ``share_attach`` never resizes.
The snapshot's ``shared_attachments`` is the number of shared attachments; ``attached`` still means the primary. An
older backend answers ``share_attach`` with ``unsupported_type``.

Automation state (CW-18 U3; additive)
-------------------------------------
A snapshot's ``automation`` is ``{state, source, detail, paused, transition,
run, tick, review, interruption, resume, retry_limit, persistence_error}``:

- ``state`` is one of :data:`AUTOMATION_STATES`: ``idle`` (no run), ``active``,
  ``held`` (an experiment run's automatic work is held; ``detail`` and
  ``tick.problems`` say why, e.g. ``user_owner_or_control_hold``), ``pausing``,
  ``paused``, ``resuming``. ``paused`` is true from the pause request until a
  resume succeeds; while it is true no new automatic work starts, a
  ``to_worker`` is answered ``held:paused`` and host log/process collection
  goes on.
- ``run``: null or ``{kind, task_id, revision, run_id, bound, error}``.
- ``tick``: null or ``{outcome, problems, at}`` of the last lifecycle tick
  (``outcome`` ``admitted``|``held``|``idle``).
- ``review`` (the 60 s worker review): ``{applies, interval_seconds, status,
  reason, review_count, last_review_at, next_due_in_seconds, pending,
  coalesced_count, exit}``. ``applies`` is false for a free-work run (no host
  run). ``status`` is the scheduler's (``waiting``, ``dispatched``, ``delayed``
  with ``reason`` ``worker_busy_or_unknown`` or ``user_priority``, ``paused``,
  ``exited``, ...); ``coalesced_count`` counts reviews merged into the pending
  one while the worker was busy. ``exit`` is the observed run exit, or null.
- ``interruption`` (the manager turn stop requested on pause): ``{state,
  pause_id, requested_at, confirmed_at, manager_ack, worker_ack,
  unknown_tool_call_ids, error}``; ``state`` is one of
  :data:`INTERRUPTION_STATES` (``requested``, ``confirmed`` once the turn stop
  was observed, ``unknown``; ``not_needed`` without a bound run or when the
  manager was idle; ``requesting`` while the pause is being carried out;
  ``none`` when not paused).
- ``resume``: null or ``{outcome, reason, at}`` of the last resume
  (``outcome`` ``resumed``|``refused``; a refused resume stays paused and
  replays nothing).
- ``retry_limit``: re-runs allowed per Task (CW-13, 3).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
import struct
from typing import Any
from uuid import UUID

from .v1 import ContractError, DisplayChunk, PaneId


CONTRACT_NAME = "workbench.ui"
VERSION = 1
SUPPORTED_VERSIONS = (VERSION,)

MAGIC = b"WBUI"
_PREFIX = struct.Struct(">4sII")
PREFIX_BYTES = _PREFIX.size
MAX_HEADER_BYTES = 64 * 1024
MAX_PASTE_BYTES = 2 * 1024 * 1024
MAX_BUFFERED_PAYLOAD_BYTES = 4 * 1024 * 1024
MAX_DISCARD_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_ID_LENGTH = 64
MAX_TERMINAL_ROWS = 1000
MAX_TERMINAL_COLUMNS = 1000
AUTOMATION_STATES = ("idle", "active", "held", "pausing", "paused", "resuming")
INTERRUPTION_STATES = ("none", "not_needed", "requesting", "requested", "confirmed", "request_failed", "unknown")
WORKER_STATES = ("idle", "busy")
TASK_KINDS = ("experiment", "work")
TASK_STATUSES = ("dispatched", "starting", "running", "waiting_report", "held", "cancelling", "finished", "blocked",
                 "closed")
# hello ``client`` names whose connection may send ``pause``/``resume`` without attaching (HB-06); the server also
# requires the connection's server-side peer uid to equal the backend euid.
NON_ATTACHED_CONTROL_CLIENTS = frozenset({"workbench-hub"})
# Task Inbox (TI-09): Hub-only requests and their field values.
INBOX_NOTICE_EVENTS = ("new", "answered", "updated", "revised", "cancelled", "linked_task_closed")
INBOX_STATES = ("NEW", "REVIEWING", "NEEDS_INFO", "READY", "RUNNING", "CLOSED")
INBOX_NOTICE_FIELDS = frozenset({"request_id", "seq", "title", "origin", "state", "excerpt", "hint"})
MAX_TASK_STATUS_IDS = 64
MAX_NOTICE_TEXT = 1000
MAX_NOTICE_TITLE = 200
MAX_REPORT_TEXT_BYTES = 64 * 1024


class ClientType(StrEnum):
    HELLO = "hello"
    ATTACH = "attach"
    DETACH = "detach"
    SNAPSHOT = "snapshot"
    INPUT = "input"
    PASTE = "paste"
    RESIZE = "resize"
    FOCUS = "focus"
    TAKEOVER_REQUEST = "takeover_request"
    TAKEOVER_CONFIRM = "takeover_confirm"
    TAKEOVER_CURRENT = "takeover_current"
    DECIDE_HOST_COMMANDS = "decide_host_commands"
    SET_HOST_EXECUTOR = "set_host_executor"
    SHELL_TAB = "shell_tab"
    HANDOFF = "handoff"
    SHUTDOWN_REQUEST = "shutdown_request"
    SHUTDOWN_CONFIRM = "shutdown_confirm"
    CONFIRM_BOOT = "confirm_boot"
    RESTART_PANE = "restart_pane"
    KILL_PANE = "kill_pane"
    STOP_COMMAND = "stop_command"
    PAUSE = "pause"
    RESUME = "resume"
    IMPORTANT_ARCHIVE_CLOSE = "important_archive_close"
    IMPORTANT_DELETE_DB = "important_delete_db"
    RAW_QUERY = "raw_query"
    RAW_STATUS = "raw_status"
    INBOX_NOTICE = "inbox_notice"
    TASK_STATUS = "task_status"
    CANCEL_TASK = "cancel_task"
    SHARE_ATTACH = "share_attach"  # WBX-E1: Hub-only shared attachment (additive; the version stays 1)
    SHARE_DETACH = "share_detach"


class ServerType(StrEnum):
    WELCOME = "welcome"
    REJECT = "reject"
    RESULT = "result"
    DISPLAY = "display"
    STATE = "state"
    CLOSING = "closing"


class Reason(StrEnum):
    VERSION_MISMATCH = "version_mismatch"
    PROTOCOL_ERROR = "protocol_error"
    HELLO_REQUIRED = "hello_required"
    FRAME_TOO_LARGE = "frame_too_large"
    PASTE_TOO_LARGE = "paste_too_large"
    QUEUE_FULL = "queue_full"
    INVALID_MESSAGE = "invalid_message"
    UNSUPPORTED_TYPE = "unsupported_type"
    NOT_ATTACHED = "not_attached"
    ATTACHED_ELSEWHERE = "attached_elsewhere"
    PANE_UNAVAILABLE = "pane_unavailable"
    INPUT_OWNER_MANAGER = "input_owner_manager"
    INPUT_TARGET_UNKNOWN = "input_target_unknown"
    TAKEOVER_HELD = "takeover_held"
    HANDOFF_HELD = "handoff_held"
    SHUTDOWN_NOT_REQUESTED = "shutdown_not_requested"
    SHUTDOWN_TOKEN_MISMATCH = "shutdown_token_mismatch"
    BOOT_CONFIRMATION_NOT_REQUIRED = "boot_confirmation_not_required"
    BOOT_ID_MISMATCH = "boot_id_mismatch"
    BOOT_CONFIRMATION_NOT_SAVED = "boot_confirmation_not_saved"  # CW-19: the hold stays until it is durable
    BACKEND_NOT_READY = "backend_not_ready"
    SLOW_CLIENT = "slow_client"
    BACKEND_SHUTDOWN = "backend_shutdown"
    PANE_ALIVE = "pane_alive"
    PANE_NOT_RESTARTABLE = "pane_not_restartable"
    RESTART_IN_PROGRESS = "restart_in_progress"
    RESTART_FAILED = "restart_failed"
    PANE_NOT_KILLABLE = "pane_not_killable"
    PANE_EXITED = "pane_exited"
    KILL_IN_PROGRESS = "kill_in_progress"
    KILL_FAILED = "kill_failed"
    INTERNAL_ERROR = "internal_error"
    HOST_SHELL_AUTOMATION = "host_shell_automation"
    RESUME_NOT_RECONCILED = "resume_not_reconciled"
    TASK_CHANGED = "task_changed"  # Task Inbox cancel_task: the Task or its command is not what was confirmed
    RESIZE_OWNED_BY_UI = "resize_owned_by_ui"  # WBX-E1: a shared attachment's resize while a UI is attached


# Requests whose ``id`` is mandatory. ``hello`` is answered by welcome/reject.
_REQUEST_TYPES = frozenset(ClientType) - {ClientType.HELLO}
_PAYLOAD_TYPES = frozenset({ClientType.INPUT, ClientType.PASTE})
# Requests that carry no field besides ``v``/``type``/``id``; any other field is refused (WBX-E1)
_FIELDLESS_TYPES = frozenset({ClientType.SHARE_ATTACH, ClientType.SHARE_DETACH})


class ProtocolError(ContractError):
    """The byte stream cannot be trusted any more; close the connection."""


@dataclass(frozen=True, slots=True)
class Frame:
    header: dict[str, Any]
    payload: bytes
    # Size of a consumed payload that was too large to retain. When non-zero the
    # payload field is empty and the receiver must reject the frame as a whole.
    discarded_bytes: int = 0


def encode_frame(header: dict[str, Any], payload: bytes = b"") -> bytes:
    if not isinstance(header, dict) or not isinstance(header.get("type"), str):
        raise ContractError("frame header must be an object with a type")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ContractError("frame payload must be raw bytes")
    try:
        encoded = json.dumps(header, separators=(",", ":"), ensure_ascii=False,
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ContractError("frame header must be JSON-compatible") from exc
    payload = bytes(payload)
    if len(encoded) > MAX_HEADER_BYTES:
        raise ContractError("frame header exceeds its bound")
    if len(payload) > MAX_DISCARD_PAYLOAD_BYTES:
        raise ContractError("frame payload exceeds its bound")
    return _PREFIX.pack(MAGIC, len(encoded), len(payload)) + encoded + payload


class FrameDecoder:
    """Incremental decoder. Oversized payloads are consumed, not retained."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._header: dict[str, Any] | None = None
        self._payload_length = 0
        self._discard_remaining = 0
        self._discard_total = 0
        self.failed = False

    def feed(self, data: bytes) -> list[Frame]:
        if self.failed:
            raise ProtocolError("decoder already failed")
        self._buffer.extend(data)
        frames: list[Frame] = []
        try:
            while True:
                frame = self._next()
                if frame is None:
                    return frames
                frames.append(frame)
        except ProtocolError:
            self.failed = True
            self._buffer.clear()
            raise

    def _next(self) -> Frame | None:
        if self._discard_remaining:
            take = min(self._discard_remaining, len(self._buffer))
            del self._buffer[:take]
            self._discard_remaining -= take
            if self._discard_remaining:
                return None
            header, self._header = self._header, None
            assert header is not None
            return Frame(header, b"", self._discard_total)
        if self._header is None:
            if len(self._buffer) < PREFIX_BYTES:
                return None
            magic, header_length, payload_length = _PREFIX.unpack_from(self._buffer)
            if magic != MAGIC:
                raise ProtocolError("bad frame magic")
            if header_length < 2 or header_length > MAX_HEADER_BYTES:
                raise ProtocolError("frame header length is out of bounds")
            if payload_length > MAX_DISCARD_PAYLOAD_BYTES:
                raise ProtocolError("frame payload length is out of bounds")
            if len(self._buffer) < PREFIX_BYTES + header_length:
                return None
            raw = bytes(self._buffer[PREFIX_BYTES:PREFIX_BYTES + header_length])
            del self._buffer[:PREFIX_BYTES + header_length]
            try:
                header = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ProtocolError("frame header is not UTF-8 JSON") from exc
            if not isinstance(header, dict) or not isinstance(header.get("type"), str):
                raise ProtocolError("frame header must be an object with a type")
            self._header, self._payload_length = header, payload_length
            if payload_length > MAX_BUFFERED_PAYLOAD_BYTES:
                self._discard_remaining = self._discard_total = payload_length
                return self._next()
        if len(self._buffer) < self._payload_length:
            return None
        payload = bytes(self._buffer[:self._payload_length])
        del self._buffer[:self._payload_length]
        header, self._header = self._header, None
        return Frame(header, payload)


def negotiate(versions: object) -> int | None:
    """Return the highest mutually supported version, or None."""
    if (not isinstance(versions, list) or not versions or len(versions) > 16
            or any(type(item) is not int for item in versions)):
        return None
    common = set(versions) & set(SUPPORTED_VERSIONS)
    return max(common) if common else None


def version_matches(header: dict[str, Any], version: int) -> bool:
    value = header.get("v")
    return type(value) is int and value == version


def hello(client: str, versions: tuple[int, ...] = SUPPORTED_VERSIONS) -> dict[str, Any]:
    return {"type": ClientType.HELLO.value, "versions": list(versions), "client": client}


@dataclass(frozen=True, slots=True)
class ClientMessage:
    type: ClientType
    id: str | None
    fields: dict[str, Any]
    payload: bytes
    discarded_bytes: int = 0


def _request_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ID_LENGTH or not value.isprintable():
        raise ContractError("request id must be a short printable string")
    return value


def _pane(value: object) -> PaneId:
    try:
        return PaneId(value)
    except ValueError as exc:
        raise ContractError("pane must be a supported PaneId") from exc


def _dimension(value: object, field: str, limit: int) -> int:
    if type(value) is not int or value < 1 or value > limit:
        raise ContractError(f"{field} must be an integer between 1 and {limit}")
    return value


def _canonical_uuid(value: object, field: str) -> str:
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError(value)
    except (ValueError, TypeError) as exc:
        raise ContractError(f"{field} must be a canonical UUID") from exc
    return value


def parse_client_frame(frame: Frame, version: int | None) -> ClientMessage:
    """Validate one client frame. ``version`` is None before ``welcome``."""
    header = frame.header
    try:
        kind = ClientType(header.get("type"))
    except ValueError as exc:
        raise ContractError(f"unsupported client message type: {header.get('type')!r}") from exc
    if kind is ClientType.HELLO:
        if version is not None:
            raise ContractError("hello is only valid once")
        if frame.payload or frame.discarded_bytes:
            raise ContractError("hello carries no payload")
        if not isinstance(header.get("client", ""), str) or len(header.get("client", "")) > MAX_ID_LENGTH:
            raise ContractError("client name must be a short string")
        return ClientMessage(kind, None, {"versions": header.get("versions"),
                                          "client": header.get("client", "")}, b"")
    if version is None:
        raise ContractError("hello required")
    if not version_matches(header, version):
        raise ContractError("frame version does not match the negotiated version")
    request_id = _request_id(header.get("id"))
    if kind not in _PAYLOAD_TYPES and (frame.payload or frame.discarded_bytes):
        raise ContractError(f"{kind.value} carries no payload")
    fields: dict[str, Any] = {}
    if kind in _FIELDLESS_TYPES:
        extra = sorted(set(header) - {"v", "type", "id"})
        if extra:
            raise ContractError(f"{kind.value} carries no fields: {', '.join(map(str, extra))}")
    elif kind in _PAYLOAD_TYPES:
        fields["pane"] = _pane(header.get("pane"))
    elif kind is ClientType.SHELL_TAB:
        op = header.get("op")
        if op not in ("new_local", "new_ssh", "close", "enable", "disable", "executor", "executor_all",
                      "input", "resize", "rename"):
            raise ContractError("unknown shell_tab operation")
        fields["op"] = op
        if op == "new_ssh":
            fields["destination"] = _request_id(header.get("destination"))
        if op == "executor_all":
            targets = header.get("targets")
            if not isinstance(targets, list) or not 1 <= len(targets) <= 13:
                raise ContractError("expected 1 to 13 shell targets")
            seen = set()
            for target in targets:
                if not isinstance(target, dict) or set(target) != {"shell_id", "generation", "epoch"}:
                    raise ContractError("invalid shell target")
                key = _request_id(target["shell_id"])
                if key in seen:
                    raise ContractError("duplicate shell target")
                seen.add(key)
                _dimension(target["generation"], "generation", 2**63 - 1)
                _request_id(target["epoch"])
            fields["targets"] = targets
        elif op not in ("new_local", "new_ssh"):
            fields["shell_id"] = _request_id(header.get("shell_id"))
            fields["generation"] = _dimension(header.get("generation"), "generation", 2**63 - 1)
        if op == "rename":
            title = header.get("title")
            if not isinstance(title, str) or not title.isprintable() or not 1 <= len(title.strip()) <= 32:
                raise ContractError("title must contain 1 to 32 printable characters")
            fields["title"] = title.strip()
        if op in ("executor", "executor_all"):
            if header.get("executor") not in ("worker", "manager"):
                raise ContractError("invalid shell executor")
            fields["executor"] = header["executor"]
            if op == "executor":
                fields["epoch"] = _request_id(header.get("epoch"))
        if op == "resize":
            fields["rows"] = _dimension(header.get("rows"), "rows", MAX_TERMINAL_ROWS)
            fields["cols"] = _dimension(header.get("cols"), "cols", MAX_TERMINAL_COLUMNS)
        if op == "input":
            import base64
            data = header.get("data_b64")
            if not isinstance(data, str) or not data:
                raise ContractError("missing input data")
            try:
                base64.b64decode(data, validate=True)
            except ValueError as exc:
                raise ContractError("invalid base64 input") from exc
            fields["data_b64"] = data
        if set(header) - {"v", "type", "id"} != set(fields):
            raise ContractError("unexpected shell_tab fields")
    elif kind is ClientType.RESIZE:
        fields["pane"] = _pane(header.get("pane")) if header.get("pane") is not None else None
        fields["rows"] = _dimension(header.get("rows"), "rows", MAX_TERMINAL_ROWS)
        fields["cols"] = _dimension(header.get("cols"), "cols", MAX_TERMINAL_COLUMNS)
    elif kind in {ClientType.FOCUS, ClientType.RESTART_PANE, ClientType.KILL_PANE}:
        fields["pane"] = _pane(header.get("pane"))
    elif kind is ClientType.ATTACH:
        size = header.get("size")
        if size is not None:
            if not isinstance(size, dict) or set(size) != {"rows", "cols"}:
                raise ContractError("attach size must be {rows, cols}")
            fields["size"] = (_dimension(size["rows"], "rows", MAX_TERMINAL_ROWS),
                              _dimension(size["cols"], "cols", MAX_TERMINAL_COLUMNS))
        else:
            fields["size"] = None
    elif kind is ClientType.DECIDE_HOST_COMMANDS:
        fields["approval_id"] = _request_id(header.get("approval_id"))
        if type(header.get("approve")) is not bool:
            raise ContractError("approve must be a boolean")
        fields["approve"] = header["approve"]
    elif kind is ClientType.SET_HOST_EXECUTOR:
        if header.get("executor") not in ("worker", "manager"):
            raise ContractError("executor must be worker or manager")
        fields["executor"] = header["executor"]
        fields["epoch"] = _request_id(header.get("epoch"))
    elif kind is ClientType.TAKEOVER_CURRENT:
        target = header.get("target")
        if not isinstance(target, dict) or set(target) != {"generation", "request_id", "owner_epoch"}:
            raise ContractError("target must be {generation, request_id, owner_epoch}")
        for field in ("generation", "owner_epoch"):
            if type(target[field]) is not int or target[field] < 1:
                raise ContractError(f"target.{field} must be a positive integer")
        fields["target"] = {**target, "request_id": _request_id(target["request_id"])}
    elif kind is ClientType.STOP_COMMAND:
        fields["command_id"] = _canonical_uuid(header.get("command_id"), "command_id")
    elif kind is ClientType.SHUTDOWN_CONFIRM:
        fields["token"] = _request_id(header.get("token"))
    elif kind is ClientType.CONFIRM_BOOT:
        boot_id = header.get("boot_id")
        if not isinstance(boot_id, str) or not boot_id or len(boot_id) > 64:
            raise ContractError("boot_id must be a short string")
        fields["boot_id"] = boot_id
    elif kind is ClientType.RESUME:
        if type(header.get("reconciled")) is not bool:
            raise ContractError("resume needs reconciled (a boolean)")
        fields["reconciled"] = header["reconciled"]
    elif kind is ClientType.IMPORTANT_ARCHIVE_CLOSE:
        if header.get("subject_kind") not in ("task", "command"):
            raise ContractError("subject_kind must be task or command")
        fields["subject_kind"] = header["subject_kind"]
        fields["subject_id"] = _canonical_uuid(header.get("subject_id"), "subject_id")
        if header.get("confirmed") is not True:
            raise ContractError("archival close needs explicit confirmation")
    elif kind is ClientType.IMPORTANT_DELETE_DB:
        fields["db_uuid"] = _canonical_uuid(header.get("db_uuid"), "db_uuid")
        if header.get("confirmed") is not True:
            raise ContractError("database deletion needs explicit confirmation")
    elif kind is ClientType.RAW_QUERY:
        if header.get("source_kind") not in ("run", "command"):
            raise ContractError("raw source_kind must be run or command")
        fields["source_kind"] = header["source_kind"]
        fields["source_id"] = _canonical_uuid(header.get("source_id"), "source_id")
        if type(header.get("offset")) is not int or header["offset"] < 0:
            raise ContractError("raw offset must be nonnegative")
        if type(header.get("limit")) is not int or not 1 <= header["limit"] <= 32 * 1024:
            raise ContractError("raw UI page must be 1..32768 bytes")
        fields["offset"], fields["limit"] = header["offset"], header["limit"]
    elif kind is ClientType.INBOX_NOTICE:
        fields.update(_inbox_notice(header))
    elif kind is ClientType.TASK_STATUS:
        task_ids = header.get("task_ids")
        if (not isinstance(task_ids, list) or not 1 <= len(task_ids) <= MAX_TASK_STATUS_IDS
                or len(set(map(str, task_ids))) != len(task_ids)):
            raise ContractError(f"task_ids must be 1-{MAX_TASK_STATUS_IDS} distinct Task ids")
        fields["task_ids"] = [_canonical_uuid(item, "task_ids") for item in task_ids]
        detail = header.get("detail", False)
        if type(detail) is not bool:
            raise ContractError("task_status detail must be a boolean")
        fields["detail"] = detail
    elif kind is ClientType.CANCEL_TASK:
        fields["task_id"] = _canonical_uuid(header.get("task_id"), "task_id")
        fields["request_id"] = _canonical_uuid(header.get("request_id"), "request_id")
        expect = header.get("expect")
        if not isinstance(expect, dict) or set(expect) != {"status", "command_id"}:
            raise ContractError("expect must be {status, command_id}")
        if expect["status"] not in TASK_STATUSES:
            raise ContractError("expect.status must be a Task status")
        command_id = expect["command_id"]
        fields["expect"] = {"status": expect["status"],
                            "command_id": None if command_id is None else _canonical_uuid(command_id,
                                                                                         "expect.command_id")}
        fields["reason"] = _short_text(header.get("reason"), "reason", MAX_NOTICE_TEXT, optional=True)
    return ClientMessage(kind, request_id, fields, frame.payload, frame.discarded_bytes)


def _short_text(value: object, field: str, limit: int, *, optional: bool = False, empty: bool = True) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > limit or (not empty and not value):
        raise ContractError(f"{field} must be a string of at most {limit} characters")
    return value


def _inbox_notice(header: dict[str, Any]) -> dict[str, Any]:
    request_id = _canonical_uuid(header.get("request_id"), "request_id")
    delivery_id = _canonical_uuid(header.get("delivery_id"), "delivery_id")
    if header.get("event") not in INBOX_NOTICE_EVENTS:
        raise ContractError(f"event must be one of {', '.join(INBOX_NOTICE_EVENTS)}")
    fields = header.get("fields")
    if not isinstance(fields, dict) or set(fields) != INBOX_NOTICE_FIELDS:
        raise ContractError("fields must be {" + ", ".join(sorted(INBOX_NOTICE_FIELDS)) + "}")
    if fields["request_id"] != request_id:
        raise ContractError("fields.request_id must be the notice's request_id")
    if type(fields["seq"]) is not int or fields["seq"] < 1:
        raise ContractError("fields.seq must be a positive integer")
    _short_text(fields["title"], "fields.title", MAX_NOTICE_TITLE, empty=False)
    if not isinstance(fields["origin"], dict):
        raise ContractError("fields.origin must be an object")
    if fields["state"] not in INBOX_STATES:
        raise ContractError("fields.state must be a request state")
    _short_text(fields["excerpt"], "fields.excerpt", MAX_NOTICE_TEXT)
    _short_text(fields["hint"], "fields.hint", MAX_NOTICE_TEXT, optional=True)
    return {"request_id": request_id, "delivery_id": delivery_id, "event": header["event"], "fields": dict(fields)}


def request(kind: ClientType, request_id: str, /, **fields: Any) -> dict[str, Any]:
    """``request_id`` is the frame ``id`` (positional: ``inbox_notice``/``cancel_task`` carry a ``request_id`` field)."""
    return {"v": VERSION, "type": kind.value, "id": request_id, **fields}


def result(request_id: str | None, ok: bool, *, reason: Reason | None = None,
           detail: str | None = None, **fields: Any) -> dict[str, Any]:
    header: dict[str, Any] = {"v": VERSION, "type": ServerType.RESULT.value, "id": request_id, "ok": ok}
    if reason is not None:
        header["reason"] = reason.value
    if detail is not None:
        header["detail"] = detail
    header.update(fields)
    return header


def reject(reason: Reason, detail: str) -> dict[str, Any]:
    return {"type": ServerType.REJECT.value, "reason": reason.value, "detail": detail,
            "supported": list(SUPPORTED_VERSIONS)}


def encode_display(chunk: DisplayChunk, *, replay: bool = False) -> bytes:
    if not isinstance(chunk, DisplayChunk):
        raise ContractError("DisplayChunk required")
    header = {"v": VERSION, "type": ServerType.DISPLAY.value, "pane": chunk.pane_id.value,
              "session_id": chunk.session_id, "generation": chunk.session_generation,
              "sequence": chunk.sequence}
    if replay:
        header["replay"] = True
    return encode_frame(header, chunk.data)


def decode_display(frame: Frame) -> DisplayChunk:
    header = frame.header
    if header.get("type") != ServerType.DISPLAY.value or frame.discarded_bytes:
        raise ContractError("display frame expected")
    return DisplayChunk(session_id=header.get("session_id"), session_generation=header.get("generation"),
                        pane_id=_pane(header.get("pane")), sequence=header.get("sequence"),
                        data=frame.payload)


__all__ = [
    "CONTRACT_NAME", "VERSION", "SUPPORTED_VERSIONS", "MAGIC", "PREFIX_BYTES",
    "MAX_HEADER_BYTES", "MAX_PASTE_BYTES", "MAX_BUFFERED_PAYLOAD_BYTES",
    "MAX_DISCARD_PAYLOAD_BYTES", "AUTOMATION_STATES", "INTERRUPTION_STATES", "TASK_KINDS", "TASK_STATUSES", "WORKER_STATES", "version_matches", "ClientType", "ServerType", "Reason", "ProtocolError",
    "Frame", "FrameDecoder", "ClientMessage", "encode_frame", "negotiate", "hello",
    "parse_client_frame", "request", "result", "reject", "encode_display", "decode_display",
]
