"""The production backend process: owns three PTYs, the bridge and the stores.

It runs in its own session (``setsid``) apart from any UI, holds a per-data-dir
instance lock for its whole lifetime and serves ui_v1 on ``ui.sock``. UI
connections come and go; only a confirmed shutdown request or a signal stops
it. It never starts a Task run or replays a request. The only processes it
starts again, when an attached UI asks for it, are an exited manager/worker OMP,
as a new session with its start-up command (C-D62), and an exited host shell, as
a new persistent shell started like the first one (C-D63). The backend itself is
never restarted. The only live pane it ends on request is the worker OMP, when
the manager calls ``restart_worker`` (C-D70 (3): only the worker OMP process it
started and its own session members, then a new worker session through the same
restart path); the host shell is force-killed with the members of its own
session only on the user's request (C-D63).

CW-19: before anything else (no pane, no TaskFlow load, no UI socket, no
record overwrite) ``StartupReconciler`` compares the previous incarnation's
record with the boot marker and ``/proc``; a changed or unknown boot holds every
Workbench-originated automatic action until the CLI ``confirm-boot`` (C-D71
(3)). Processes the previous backend left running are never signalled by
Workbench itself; the manager may end a proven one with ``stop_survivor``
(C-D71 (1)). A same-boot (or confirmed) restart with an open Task sends the new
manager session one ``backend_restarted`` notice (C-D71 (2)).
"""

from __future__ import annotations

from contextlib import nullcontext

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time
import traceback
import weakref
from typing import Any, Mapping, Sequence
from uuid import uuid4

from workbench.app.lifecycle import LifecycleJournal
from workbench.app.recovery import (
    BOOT_HOLD, METADATA_HOLD, MODEL_HOLD_PREFIX, SHUTDOWN_HOLD, AdmissionHold, PauseStore, StartupReconciler, StartupResult,
    SurvivorRegistry, model_hold, observe,
)
from workbench.backend.automation import AutomationController
from workbench.backend.records_service import RecordService
from workbench.backend.boot import FRESH, BootState, BootStore, read_boot_id
from workbench.backend.flow import (
    HANDOFF_JOURNAL_NAME, HandoffService, accepts_keyword, environment_value_findings, rejected, sensitive_environment_values,
)
from workbench.backend.flow_recovery import (
    BACKEND_RESTARTED_HINT, RESTART_WORKER_TOOL, restart_detail, RESTARTS_SHOWN, STATUS_REPORTS_MAX, STATUS_TOOL,
    STOP_COMMAND_TOOL, STOP_SURVIVOR_TOOL, WatchPorts, Watchdog, bounded, validate_restart_arguments,
    validate_status_arguments, validate_stop_command_arguments, validate_stop_survivor_arguments,
)
from workbench.backend.flow_tasks import FLOW_LEDGER_NAME, ExperimentPorts, TaskFlow
from workbench.backend.command_stop import CommandStopService
from workbench.backend.flow_terminal import (
    ABANDON_TOOL, TERMINAL_DIRECTORY, TERMINAL_TOOL, HostGate, TerminalService,
)
from workbench.backend.launcher import (
    ISOLATION_PROVIDER_IDS, LaunchPlan, check_isolation, default_skills_dir, isolation_check_environment,
    load_model_table, omp_command, omp_environment, pending_isolation, role_overlay, role_skill_allowlist, shell_environment,
    summarize_isolation, write_role_overlay,
)
from workbench.backend import pi_runtime
from workbench.backend.omp_home import (
    OmpHome, home_environment, natives_status, prepare_omp_home, verify_omp_home)
from workbench.backend.panes import (
    DetachedChildren, HostShellPort, OmpPane, Pane, ShellPane, process_ref, ref_dict,
)
from workbench.backend.paths import (
    BackendLocked, DataLayout, InstanceLock, ensure_private_dir, unlink_stale_socket, write_private_json,
)
from workbench.backend.ui_server import Held, UiServer
from workbench.contracts import ui_v1
from workbench.contracts.ui_v1 import Reason
from workbench.contracts.v1 import ActorRole, DisplayChunk, PaneId
from workbench.ipc.bridge_g3.mailbox import BridgeDisconnected, G3BridgeServer, MailboxError, TaskMailbox
from workbench.policy.pause_automation.journal import PauseJournal
from workbench.runtime.process_evidence import LinuxProcessProbe, ProcessRef
from workbench.storage.log_raw.store import RawLogStore, DEFAULT_PER_RUN_LIMIT, DEFAULT_PROJECT_LIMIT
from workbench.storage.log_raw.segments import SegmentedRawStore
from workbench.storage.log_raw.port import DisabledSegmentedRawPort, raw_query, raw_usage
from workbench.storage.important_log import ActiveSubjectLog, ImportantLogCatalog, ImportantLogReader
from workbench.contracts.logs_v1 import parse_subject_ref
from workbench.backend.summary_adapter import SDKSummaryAdapter
from workbench.backend.summary_compatibility import SummaryCompatibility
from workbench.backend.summary_compat_identity import compatibility_boundary, current_omp_identity
from workbench.backend.raw_rotation import RawRotationPolicy
from workbench.backend.summary_scheduler import SummaryScheduler, SummarySourceCollector, reconcile_summary_requests
from workbench.tasks.repository import TaskRepository
from workbench.terminal.shell_g2.prototype import ShellChoice, UnsafeShellState
from workbench.workflow.run import TaskWorkflow
from workbench.workflow.worker_port import G3WorkerResponsePort

EXIT_LOCKED = 75
READY_TIMEOUT = 90.0
TASK_STATUS_BUDGET = 2.0  # TI-09: total seconds of one ui_v1 task_status on the UI loop thread
STATE_INTERVAL = 0.25
SHUTDOWN_TOKEN_TTL = 120.0
# C-AC-22 (CW-16 O4): the confirm answer is sent before the close starts; the CLI then waits for the result up to
# this bound, the sum (rounded up) of the bounded waits in ``_close`` (thread joins: watchdog 7, run fence 2,
# automation 3x10, TaskFlow 10, terminal 5 each, isolation 15, handoff lanes 25 each; panes: OMPs together 3 + 2 + 2,
# detached children 5 + 2; UI flush 2). A normal close takes a few seconds; the bound only matters for a hang.
SHUTDOWN_RESULT_DEADLINE = 150.0
SHUTDOWN_ANSWER_FLUSH = 1.0  # how long the close waits to send queued answers (the confirm) before it starts
OMP_TERM_GRACE = 3.0  # both OMPs get SIGTERM together and share this grace (an OMP aborting a turn may need it all)
OMP_ROLES = (("manager", PaneId.MANAGER_OMP), ("worker", PaneId.WORKER_OMP))
ISOLATION_JOIN_TIMEOUT = 15.0
RESTART_HISTORY = 20
NOTICE_LOCK_WAIT = 0.2  # C-D68 (8): a delivery to the worker in progress defers a terminal notice
# C-D70 (3): restart_worker asks the worker OMP to end, waits this long, then KILLs its own session members.
RESTART_GRACE = 3.0
RESTART_JOB_BUDGET = 8.0  # the tool waits this long (from the request) for the restart itself ...
RESTART_TOOL_BUDGET = 9.0  # ... and until here for the new worker's bridge registration (the bridge waits 10 s)
WATCH_EVENTS = ("agent_start", "agent_end", "tool_execution_start")  # a worker turn the watchdog did not probe
PREVIOUS_INDEX_RETRY = 30.0  # C-T2: after a failed journal read the previous-backend index is tried again this late
METADATA_RETRY = 5.0  # CW-19: while metadata writes fail, the backend record is tried again this often
SURVIVOR_STOPS_KEPT = 20


@dataclass(eq=False)
class _RestartJob:
    """One manager restart_worker request, carried out on the backend loop (it owns the pane table)."""

    reason: str
    requester: str
    at: float
    phase: str = "new"  # new | terminating
    deadline: float = 0.0
    terminated: bool = False
    result: dict[str, Any] | None = None
    done: threading.Event = field(default_factory=threading.Event)


PAUSE_STORE_SOURCE = "automation_pause"  # AutomationController's metadata source for automation.json


def _log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} backend[{os.getpid()}] {message}", flush=True)


INBOX_NOTICES_KEPT = 256  # TI-10: delivery ids remembered so the same notice is never queued twice

class Backend:
    """ui_v1 controller plus the backend-owned ports CW-06/CW-18/CW-19 consume."""

    def __init__(self, layout: DataLayout, plan: LaunchPlan, *, project_dir: str,
                 environment: dict[str, str], boot_source: Any = read_boot_id,
                 important_writer_lease_timeout_s: float = 0.1,
                 disabled_raw_store: SegmentedRawStore | None = None,
                 summary_runtime: Any = None, summary_compatibility: Any = None):
        self.layout, self.plan, self.project_dir = layout, plan, project_dir
        self.project_id = None
        if os.path.lexists(layout.root / 'project.json'):
            from workbench.backend.project import read_project_marker
            marker = read_project_marker(layout.root)
            if marker['project_root'] != project_dir:
                raise ValueError('backend project root differs from the durable project marker')
            self.project_id = marker['project_id']
        self.summary_runtime = summary_runtime
        self.summary_compatibility = summary_compatibility
        self.summary_scheduler: SummaryScheduler | None = None
        self._prior_summary_receipt: dict[str, Any] | None = None
        self.environment = dict(environment)
        self.important_writer_lease_timeout_s = important_writer_lease_timeout_s
        self.phase, self.reason = "starting", None
        self.started_wall = time.time()
        self.ref = process_ref("backend", os.getpid())
        # CW-19: the boot marker source (injectable for tests), the durable boot record, the admission hold,
        # the start-up reconcile report, the previous incarnation's survivors and the durable pause.
        self._boot_source = boot_source
        self.boot_store = BootStore(layout.root / "boot.json", boot_source=boot_source)
        self.boot = {"boot_id": self.boot_store.current_boot(), "confirmation_required": False, "confirmed": None}
        self.hold = AdmissionHold()
        self.startup: dict[str, Any] | None = None
        self.survivors = SurvivorRegistry([], boot_source)
        self.survivor_stops: list[dict[str, Any]] = []
        self.pause_store = PauseStore(layout.root / "automation.json")
        self._restart_notice: dict[str, Any] | None = None
        self._metadata_failures: dict[str, str] = {}
        self._metadata_lock = threading.Lock()
        # CW-19 U3 (C-D71 (4)): per-role model error state from the bridge's model_turn_result events
        self._model: dict[str, dict[str, Any]] = {}
        self._model_cursor = 0
        # p27-cw19-fix-01 (P2-2): the hold check of a tool call reads the events received before it, so the turn
        # that lifts a model hold is not refused its own tool calls; side effects run later on the loop.
        self._model_lock = threading.Lock()
        self._model_effects: list[tuple[str, bool]] = []
        self._last_raw: dict[str, Any] | None = None
        self._metadata_retry_at = 0.0
        self._record_error: str | None = None
        self.automation: dict[str, Any] = {"state": "not_configured", "source": "backend",
                                           "detail": "automation flow is not bound (CW-18)"}
        self.focus = PaneId.MANAGER_OMP
        self.panes: dict[PaneId, Pane] = {}
        self.shell: ShellPane | None = None
        self.bridge: G3BridgeServer | None = None
        self.mailbox: TaskMailbox | None = None
        # CW-18 to_worker/to_manager (C-D64/C-D65): HandoffService with the TaskFlow policy (U2).
        self.handoffs: HandoffService | None = None
        self.flow: TaskFlow | None = None
        # C-D68: the worker's terminal tool (its only command execution path), sharing the host-shell gate.
        self.terminal: TerminalService | None = None
        self.command_stop: CommandStopService | None = None
        # ui_v1 pause/resume go to these; CW-18 U3 binds them to the AutomationController in _open.
        self.pause_hook = self._default_pause
        self.resume_hook = self._default_resume
        # CW-18 U3: lifecycle tick, 60 s worker review and pause/resume for the active run.
        self.automation_loop: AutomationController | None = None
        self.repository: TaskRepository | None = None
        self.raw_logs: RawLogStore | None = None
        self.segmented_raw_port = (DisabledSegmentedRawPort(disabled_raw_store)
                                   if disabled_raw_store is not None else None)
        self._raw_port_lock = threading.RLock()
        self._owned_segmented_store = None
        self.raw_rotation = None
        self._raw_rotation_error = None
        self.important_catalog: ImportantLogCatalog | None = None
        self.subject_log: ActiveSubjectLog | None = None
        self.important_storage_status: dict[str, Any] = {"state": "not_open"}
        self._important_capture_unknown = False
        self._important_storage_at = 0.0
        self._important_binding_lock = threading.Lock()
        self._important_workflows: weakref.WeakSet[TaskWorkflow] = weakref.WeakSet()
        self.pause_journal: PauseJournal | None = None
        self.lifecycle_journal: LifecycleJournal | None = None
        self.ui: UiServer | None = None
        self.inbox_link: Any = None  # Task Inbox (TI-09): workbench.backend.inbox_link.InboxLink once _open ran
        self._inbox_notices: dict[str, str] = {}  # TI-10: delivery id -> notice id (oldest first)
        self._inbox_notice_lock = threading.Lock()
        self._lock = InstanceLock(layout.lock)
        self._stop_signal: int | None = None
        self._shutdown_token: tuple[str, float] | None = None
        self._shutdown_signature: str | None = None
        self._shutdown_confirmed = False
        self._last_state_digest: str | None = None
        self._last_state_at = 0.0
        self.shutdown_result: dict[str, Any] | None = None
        # C-D59 start-up isolation check: runs off the UI loop in one thread.
        self.omp_isolation: dict[str, Any] = pending_isolation(plan.omp_version)
        self._isolation_notes: list[str] = []
        self._isolation_cancel = threading.Event()
        self._isolation_thread: threading.Thread | None = None
        self._isolation_dirty = False
        self._isolation_lock = threading.Lock()
        self._isolation_results: dict[str, dict[str, Any]] = {}
        self._isolation_rechecking: set[str] = set()
        # C-D64 Workbench-owned OMP home, prepared at start and again before an OMP restart.
        self.omp_home: OmpHome | None = None
        # C-D62 restart: each OMP pane's start-up launch, kept for the backend lifetime.
        self._launch: dict[PaneId, dict[str, Any]] = {}
        self._restart_lock = threading.Lock()
        self.restarts: list[dict[str, Any]] = []
        # CW-16 B3 F1: detached children of Workbench OMPs (e.g. the OMP daemon broker), by pidfd
        self.omp_children = DetachedChildren()
        # C-D63: the host shell's start-up environment and cwd, and its kill/restart serialisation.
        self._shell_env: dict[str, str] | None = None
        self._shell_cwd: str | None = None
        self._shell_lock = threading.Lock()
        self.kills: list[dict[str, Any]] = []
        # C-D70: the watchdog, the manager's restart_worker jobs and the manager tools' results by call key.
        self.watchdog: Watchdog | None = None
        self._restart_jobs: list[_RestartJob] = []
        self._jobs_lock = threading.Lock()
        self._jobs_closed = False  # set under _jobs_lock when the backend aborts the jobs at shutdown
        self._recovery_lock = threading.Lock()
        self._recovery_results: dict[tuple, dict[str, Any]] = {}
        self._recovery_inflight: set[tuple] = set()
        self._causes_reported: set[int] = set()
        self._previous_commands_lock = threading.Lock()
        self._previous_commands: frozenset[str] | None = None  # started-not-ended ids of the journal, built on first need
        self._previous_index_clock = time.monotonic  # C-T2: injectable clock of the failed-read retry interval
        self._previous_index_retry_at = 0.0  # no journal read before this clock value, after a failed read
        self._previous_index_error: Exception | None = None  # the last failed read: the cause of the retry-window errors

    # -- lifecycle -------------------------------------------------------
    def run(self) -> int:
        ensure_private_dir(self.layout.root)
        self.layout.check_socket_paths()
        try:
            self._lock.acquire()
        except BackendLocked:
            _log("another backend holds this data dir; not starting")
            return EXIT_LOCKED
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        status = 0
        try:
            if self.project_id is not None:
                from workbench.backend.runtime_paths import ensure_runtime_root
                ensure_runtime_root(self.layout.runtime_root, self.layout.root, self.project_id)
            self._reconcile_startup()  # CW-19: before any pane, TaskFlow load, UI socket or record overwrite
            self._open()
            self._loop()
        except BaseException:
            _log("backend failure:\n" + traceback.format_exc())
            status = 1
        finally:
            self.shutdown_result = self._close()
            _log(f"stopped: {self.shutdown_result}")
            self._lock.release()
        return status

    def _on_signal(self, signum: int, _frame: object) -> None:
        self._stop_signal = signum

    # -- CW-19: start-up reconcile, boot confirmation, admission hold -------------------------------
    def _reconcile_startup(self) -> None:
        """Compare the previous incarnation with the boot marker and /proc; never signals or resends."""
        layout = self.layout
        repository = None
        if layout.tasks.exists():
            try:
                repository = TaskRepository(layout.tasks)
            except Exception as exc:
                _log(f"startup reconcile: task metadata unreadable ({type(exc).__name__})")

        def current_run(task_id: str) -> str | None:
            if repository is None:
                raise LookupError("task metadata unavailable")
            run = repository.get_current_run(task_id)
            return None if run is None else run.get("run_id")

        def run_target(run_id: str) -> tuple[int, int] | None:
            if repository is None:
                return None
            for event in reversed(repository.get_shell_history(run_id)):
                details = event.get("details") or {}
                pid, ticks = details.get("child_pid"), details.get("child_start_ticks")
                if event.get("kind") in ("accepted", "started") and type(pid) is int and type(ticks) is int:
                    return pid, ticks
            return None

        try:
            result = StartupReconciler(layout, self.boot_store, handoff_journal=layout.workflow / HANDOFF_JOURNAL_NAME,
                                       lifecycle_journal=layout.lifecycle_journal, run_target=run_target,
                                       current_run=current_run).run()
        except Exception as exc:  # fail closed: nothing automatic starts until the user confirms the boot
            _log(f"startup reconcile failed ({type(exc).__name__}: {exc}); automatic work held until confirm-boot")
            current = self.boot_store.current_boot()
            state = BootState(current, None, None, True, "reconcile_failed", False)
            self.boot_store.state = state
            result = StartupResult(state, {"classification": "boot_unknown", "at": time.time(), "boot": state.view(),
                                           "previous": None, "probed": False, "processes": [], "survivors": [],
                                           "run": None, "outbox_lost": [], "outbox_lost_count": 0,
                                           "notes": [f"reconcile failed: {type(exc).__name__}"]})
        finally:
            if repository is not None:
                repository.close()
        self.startup = result.report
        self.boot = result.boot.view()
        self.survivors = SurvivorRegistry(result.survivors, self._boot_source)
        if result.boot.pending:
            self.hold.set(BOOT_HOLD, detail=result.boot.reason)
        if not result.boot.persisted:
            self._metadata_event("boot_record", OSError("boot record not written"))
        report = result.report
        _log(f"startup reconcile: {report['classification']} (boot {'confirmation required: ' + str(result.boot.reason) if result.boot.pending else 'ok'}); "
             f"survivors {[(item['name'], item['pid']) for item in report['survivors']]}; "
             f"run {(report.get('run') or {}).get('state')}; outbox not sent {report['outbox_lost_count']}")

    def _hold_reason(self, role: Any = None) -> str | None:
        """Why Workbench must not start automatic work into ``role`` now (C-D71 (3)/(4), C-AC-28)."""
        hold = getattr(self, "hold", None)  # a backend built without __init__ (tests) has none
        if hold is None:
            return None
        reason = hold.reason_for(role)
        if reason is not None and reason.startswith(MODEL_HOLD_PREFIX):
            # P2-2: a model_turn_result that arrived on the bridge before this request (same socket, in order)
            # is applied now, not on the next 50 ms loop poll.
            self._sync_model_events()
            reason = hold.reason_for(role)
        return reason

    def _metadata_event(self, source: str, error: BaseException | None) -> None:
        """A metadata write outcome: a failure latches the hold until a later durable write succeeds."""
        gate = getattr(getattr(self, "automation_loop", None), "metadata", None)
        if error is None:  # a durable write in the data dir succeeded: the latch opens (a new fault latches again)
            with self._metadata_lock:
                # p27-cw19-fix-01 (test P3-2): a pause/resume not yet in automation.json stays shown (and held)
                # until that file is written; the automation loop retries it and reports its own success.
                kept = {name: detail for name, detail in self._metadata_failures.items()
                        if name == PAUSE_STORE_SOURCE and source != PAUSE_STORE_SOURCE}
                self._metadata_failures.clear()
                self._metadata_failures.update(kept)
            if kept:
                return
            if gate is not None:
                gate.record_durable_metadata_success()
            if self.hold.clear(METADATA_HOLD):
                _log("metadata writes work again; automatic work admitted again")
            return
        detail = f"{source}: {type(error).__name__}"
        with self._metadata_lock:
            first = source not in self._metadata_failures
            self._metadata_failures[source] = detail
        if gate is not None:
            gate.record_metadata_failure(detail)
        self.hold.set(METADATA_HOLD, detail=detail)
        self._metadata_retry_at = time.monotonic() + METADATA_RETRY
        if first:
            _log(f"metadata write failed ({detail}); new automatic work is held, running work and logs continue")

    def _metadata_view(self) -> dict[str, Any] | None:
        with self._metadata_lock:
            sources = dict(self._metadata_failures)
        if not sources:
            return None
        return {"state": "failed", "sources": sources,
                "since": next((item["since"] for item in self.hold.view() if item["reason"] == METADATA_HOLD), None)}

    def _prepare_omp_home(self) -> OmpHome:
        home = prepare_omp_home(self.layout.root, self.environment, skills_dir=default_skills_dir(),
                                provider_ids=ISOLATION_PROVIDER_IDS, runtime_root=self.layout.runtime_root)
        # OMP has no setting for its native addon dir: say so when a Workbench OMP will extract into the user's.
        natives = natives_status(self.environment, home_environment(self.environment, home.environment()),
                                 self.plan.omp_version)
        for note in (*home.notes, *([natives["note"]] if natives["note"] else [])):
            _log(f"omp home: {note}")
            if note not in self._isolation_notes:
                self._isolation_notes.append(note)
        self.omp_home = home
        return home

    def _summary_omp_identity(self) -> dict:
        instructions = None
        try:
            if self.bridge is not None:
                peer = self.bridge.peer("manager", timeout=0)
                runtime = SDKSummaryAdapter(self.bridge, timeout=1).read_runtime(
                    expected_peer=(peer.session_id, peer.generation))
                instructions = runtime["instructions"]
        except Exception:
            pass  # Missing live readback stays unknown; no cached definition is substituted.
        return current_omp_identity(self.plan.omp, version=self.plan.omp_version, instructions=instructions,
                                    environment=self.environment)

    def _open(self) -> None:
        layout = self.layout
        _log(f"starting in {layout.root} (session {os.getsid(0)}, shell {self.plan.shell.executable})")
        # C-D64: before anything starts; an unusable home stops the start here.
        omp_home = None
        if "omp" in self._engines().values():
            omp_home = self._prepare_omp_home()
            _log(f"omp home {omp_home.root} (agent.db {'linked' if omp_home.linked else 'not linked'})")
        from workbench.backend.agent_profiles import AgentProfile, resolve_profile
        profiles = {
            role: (AgentProfile(None, "", role_skill_allowlist(role))
                   if role == "worker" and engine == "omp" and not getattr(self.plan, "worker_profile", None)
                   else resolve_profile(getattr(self.plan, role + "_profile", None), role=role,
                                        engine=engine, environment=self.environment))
            for role, engine in self._engines().items()
        }
        pi_homes = {}
        for role, engine in self._engines().items():
            if engine == "pi":
                pi_homes[role] = pi_runtime.prepare_home(layout.root, self.environment, role=role)
                pi_runtime.check_auth(self.plan, pi_homes[role], self.environment, role=role)
        ensure_private_dir(layout.workflow)
        self.repository = TaskRepository(layout.tasks)
        if self._engines()["manager"] == "pi":
            reconcile_summary_requests(self.repository)
            self._prior_summary_receipt = self.repository.latest_summary_receipt()
        os.chmod(layout.tasks, 0o600)  # SQLite journals inherit the database mode
        self.raw_logs = RawLogStore(layout.raw_logs)
        if self.summary_compatibility is None:
            self.summary_compatibility = SummaryCompatibility(layout.summary_compatibility,
                omp_identity=self._summary_omp_identity, boundary=compatibility_boundary)
        self.raw_rotation = RawRotationPolicy(layout.raw_rotation, self.summary_compatibility)
        try:
            self.important_catalog = ImportantLogCatalog(
                layout.important_logs, create=True,
                writer_lease_timeout_s=self.important_writer_lease_timeout_s)
            self.subject_log = ActiveSubjectLog(self.important_catalog)
            self.important_storage_status = {"state": "ready", "active": self.important_catalog.active_uuid(),
                                             **self._important_inventory()}
        except Exception as exc:
            # Important-log observation may fail independently of core execution.
            self.important_catalog = None
            self.subject_log = None
            self.important_storage_status = {"state": "unavailable", "reason": type(exc).__name__}
        self.pause_journal = PauseJournal(layout.pause_journal)
        self.lifecycle_journal = LifecycleJournal(layout.lifecycle_journal)
        for path in (layout.bridge_socket, layout.ui_socket):
            unlink_stale_socket(path)
        tokens = {role: str(uuid4()) for role, _ in OMP_ROLES}
        self.bridge = G3BridgeServer(layout.bridge_socket, tokens)
        self.bridge.start()
        self.mailbox = TaskMailbox(self.repository, self.bridge)
        self.handoffs = HandoffService(layout.workflow / HANDOFF_JOURNAL_NAME,
                                       mailbox_factory=self._handoff_mailbox, paused=self._automation_paused, sensitive_values=self._sensitive_values,
                                       peer_lookup=self._bridge_peer, hold=self._hold_reason,
                                       metadata=self._metadata_event)
        try:  # CW-19 R9: the outbox records before this marker belong to the previous incarnation
            self.handoffs.record({"type": "backend_start", "pid": os.getpid(),
                                  "classification": (self.startup or {}).get("classification")})
        except OSError as exc:
            self._metadata_event("handoff_journal", exc)
        self.handoffs.start()
        # CW-18 U3: one automation controller; the paused flag is the single source for every reader.
        self.automation_loop = AutomationController(
            bridge=self.bridge, database=layout.tasks, journal=self.lifecycle_journal, raw=self.raw_logs,
            shell_pane=lambda: self.shell, project_dir=self.project_dir,
            artifacts_root=ensure_private_dir(layout.workflow / "runs"), boot_marker=self.boot_store.current_boot,
            log=_log, pause_store=self.pause_store, hold=lambda: self._hold_reason("worker"),
            model_ok=lambda: (self._model.get("worker") or {}).get("state") != "error",
            metadata=self._metadata_event)
        self.pause_hook = self.automation_loop.request_pause
        self.resume_hook = self.automation_loop.request_resume
        # CW-18: Tasks under the standing delegation (C-D66) and their runs (experiment: product host shell).
        host_gate = HostGate()  # C-D68: an experiment run or a worker terminal command owns the host shell
        self.flow = TaskFlow(
            layout.workflow / FLOW_LEDGER_NAME, repository_factory=lambda: TaskRepository(layout.tasks),
            handoffs=self.handoffs, omp_idle=self._omp_idle, paused=self._automation_paused,
            experiment=ExperimentPorts(
                host_shell=self._host_shell_port, make_workflow=self._make_workflow,
                automation=self._automation_port, environment_names=self._shell_exported_names,
                worktrees_root=ensure_private_dir(layout.workflow / "worktrees"),
                artifacts_root=ensure_private_dir(layout.workflow / "runs")),
            project_dir=self.project_dir, lifecycle=self.automation_loop, host_gate=host_gate,
            worker_session=self._worker_session_key,  # C-D70 (4): a new worker session gets the full Task again
            hold=self._hold_reason, metadata=self._metadata_event,
            subject_log=self.subject_log,
            subject_capture_failure=self._mark_important_capture_unknown)
        self.flow.shell_generation = self.shell_tabs.live_generation
        self.handoffs.configure(policy=self.flow, active_task=self.flow.active_task)
        # per-command stop (command-stop CS-02); an id only the journal knows is a previous backend's (CS-05)
        self.command_stop = CommandStopService(journal=self.handoffs.record,
                                               previous_backend=self._journaled_unfinished_command)
        self.flow.command_stop = self.command_stop  # CS-09: a running experiment's host command is stoppable
        self.flow.inbox_call = self._inbox_call  # TI-11: to_worker request_id link check/commit over the Hub link
        self.flow.stop_forbidden = self._omp_pane_pids  # a stop never signals an OMP pane (explicit forbidden set)
        self._terminal_options = dict(
            handoffs=self.handoffs,
            log_root=ensure_private_dir(layout.workflow / TERMINAL_DIRECTORY), automation=self._automation_port,
            paused=self._automation_paused, hold=self._hold_reason,
            activity=self.flow.experiment_host_activity,
            sensitive_values=self._sensitive_values, active_task=self.flow.active_task,
            task_commands=self.flow.active_commands,  # C-D69 (6): a Task's commands are the only ones run
            notify=self._worker_notice,  # C-D68 (8): checks and the completion notice
            # p27-cd70-02 Q3: the completion of a previous worker session's command goes to the manager until the
            # open Task reached the current worker session
            notify_manager=lambda notice: self._notice(ActorRole.MANAGER, notice), done_target=self._done_target,
            subject_log=self.subject_log,
            subject_capture_failure=self._mark_important_capture_unknown,
            segmented_raw_port=self.segmented_raw_port,
            segmented_raw_port_factory=self._new_raw_port,
            repository_factory=lambda: TaskRepository(layout.tasks), command_stop=self.command_stop,
            task_status=self._task_status, forbidden=self._omp_pane_pids,
            # CS-O01: one refusal of a task-less command after a free-work cancel, and the after_cancel_of mark
            cancel_fence=self.flow.take_cancel_fence, after_cancel_of=self.flow.after_cancel_of)
        self.terminal = TerminalService(**self.shell_tabs.terminal_options("main"),
                                        host_shell=self._host_shell_port, gate=host_gate)
        self.flow.terminal_runs = self.terminal.runs_for_task  # the shared journal covers every local tab
        self.flow.host_commands = lambda task_id: (
            self.terminal.commands_for_task(task_id) + self.shell_tabs.commands_for_task(task_id))
        self.flow.previous_host_command = self._previous_task_command
        self.watchdog = self._make_watchdog()  # C-D70: status checks, stalled/restart/recovery notices
        # p27-cd70-02 Q2: a manager follow-up the worker accepted re-arms the status checks and worker_stalled
        self.flow.follow_up_submitted = lambda task_id: self.watchdog.worker_acted("manager_follow_up")
        self._queue_restart_notice()  # C-D71 (2): after the reconcile and TaskFlow's restart hold
        self.automation = self.automation_loop.status()
        # The role is the peer's authenticated hello role, never a frame field.
        self.bridge.set_tool_handler(self._tool_request, undelivered=self._tool_result_undelivered,
                                     peer_gone=self._bridge_peer_gone)
        # DVL-09 prepares a port only. DVL-10 owns scheduling and durable admission.
        self.summary_adapter = SDKSummaryAdapter(self.bridge)
        if self._engines()["manager"] == "omp":
            self.summary_scheduler = SummaryScheduler(
                repository_factory=lambda: TaskRepository(layout.tasks), adapter=self.summary_adapter,
                subject_log=lambda: self.subject_log,
                collector=SummarySourceCollector(layout.root, lambda: self.subject_log,
                                                 segmented=self.segmented_raw_port, raw_query_port=self._raw_source_query),
                authority_flags=self._summary_authority_flags, paused=self._automation_paused,
                priority=self._summary_priority, dispatch_ready=self._summary_dispatch_ready,
                runtime=self._summary_runtime,
                storage_ready=lambda: self.important_catalog is not None
                    and self.important_storage_status.get("state") in ("ok", "ready", "healthy"),
                compatibility=self.summary_compatibility)
        self.automation_loop.summary_scheduler = self.summary_scheduler
        from workbench.backend.inbox_link import HubPeerCheck
        from workbench.hub.paths import hub_layout
        # TI-09: inbox_notice/cancel_task come only from the verified running Hub process
        self.ui = UiServer(layout.ui_socket, self, hub_peer=HubPeerCheck(hub_layout(self.environment)))
        self._write_record()
        self._shell_env = shell_environment(self.environment)
        self._shell_cwd = os.getcwd()
        self.shell = self._wire_shell(ShellPane(self.plan.shell, dict(self._shell_env)))
        self.panes[PaneId.HOST_SHELL] = self.shell
        home = Path(self.environment.get("HOME") or Path.home())
        home_env = omp_home.environment() if omp_home is not None else {}
        checks: dict[str, tuple[list[str], dict[str, str], tuple[str, ...]]] = {}
        models = load_model_table()
        for role, pane_id in OMP_ROLES:
            profile = profiles[role]
            overlay_content = None
            if self._engines()[role] == "pi":
                pi_home = pi_homes[role]
                prompt = "\n\n".join((*pi_runtime.role_prompts(role), profile.persona))
                skills = tuple(str(default_skills_dir() / skill) for skill in profile.skills)
                command = pi_runtime.command(self.plan, pi_home, role=role, prompt=prompt, skills=skills)
                env = pi_runtime.environment(self.environment, pi_home, role=role, token=tokens[role],
                                             bridge_socket=layout.bridge_socket, version=self.plan.pi_version or "")
                check_env = dict(env, WORKBENCH_G3_BRIDGE_SOCKET=str((layout.runtime_root or layout.root) / "check.sock"),
                                 WORKBENCH_PI_ISOLATION_PROBE="1")
            else:
                env = omp_environment(self.environment, self.plan, role=role, token=tokens[role],
                                      bridge_socket=layout.bridge_socket, home=home_env, models=models)
                overlay_content = role_overlay(role, project_dir=self.project_dir, home=home, environment=env, models=models,
                                               role_skills={role: profile.skills})
                overlay = write_role_overlay(layout.root, role, overlay_content)
                command = omp_command(self.plan, overlay, append_system_prompt=profile.persona)
                check_env = isolation_check_environment(
                    self.environment, self.plan, role=role,
                    absent_socket=(layout.runtime_root or layout.root) / "check.sock", home=home_env)
            checks[role] = (command, check_env, profile.skills)
            if self._engines()[role] == "pi":
                self._verify_pi_launch(role, checks[role])
            self.panes[pane_id] = OmpPane(pane_id, role, command, env, cwd=self.project_dir)
            # The role token lives in the bridge, the OMP child environment and this
            # in-memory launch (never on disk) so an exited pane restarts as the same role.
            self._launch[pane_id] = {"role": role, "overlay": overlay_content, "command": list(command),
                                     "env": dict(env), "check": checks[role]}
        del tokens
        self._ready_deadline = time.monotonic() + READY_TIMEOUT
        self._write_record()
        self.flow.start()
        self.automation_loop.start()
        self.terminal.start()
        self.watchdog.start()
        # Only OMP has an advisory background probe. Pi must prove the role before a live PTY starts.
        remaining = {role: check for role, check in checks.items() if self._engines()[role] == "omp"}
        if remaining:
            self.omp_isolation = pending_isolation(self.plan.omp_version)
            self._isolation_thread = threading.Thread(target=self._run_isolation_check, args=(remaining,),
                                                      name="omp-isolation-check", daemon=True)
            self._isolation_thread.start()
        self._start_inbox_link()

    def _start_inbox_link(self) -> None:
        """Task Inbox (TI-09): this backend's hub_v1 link (backend principal), after ``backend.json`` names this
        process. It never starts a Hub and contacts one only while the Hub registry (read only) lists this project id
        with this root; otherwise it only re-reads the registry every 5 s. Core work is unaffected either way."""
        if self.project_id is None:
            return
        from workbench.backend.inbox_link import InboxLink
        try:
            self.inbox_link = InboxLink(self.project_id, environment=self.environment, root=self.project_dir)
            self.inbox_link.start()
        except Exception as exc:  # the inbox is optional; the backend runs without it
            self.inbox_link = None
            _log(f"inbox link not started: {type(exc).__name__}: {exc}")

    def _verify_pi_launch(self, role: str, check) -> None:
        self._run_isolation_check({role: check})
        result = self.omp_isolation.get("roles", {}).get(role) or {}
        if not result.get("ok"):
            raise RuntimeError(f"Pi {role} isolation failed. Check role tools, skills and project files.")

    def _run_isolation_check(self, checks: dict[str, tuple[list[str], dict[str, str], tuple[str, ...]]],
                             *, recheck: bool = False) -> None:
        """Inspect each role's launch command using RPC without a model call.

        At start-up this checks both roles once; after a pane restart (C-D62) it
        re-checks that role and the summary combines it with the other role's result.
        """
        results: dict[str, dict[str, Any]] = {}
        failure: str | None = None
        try:
            for role, (command, env, allowed) in checks.items():
                if self._isolation_cancel.is_set():
                    break
                before = verify_omp_home(self.omp_home) if self.omp_home is not None else []
                checker = pi_runtime.check_isolation if env.get("WORKBENCH_AGENT_ENGINE") == "pi" else check_isolation
                result = checker(command, cwd=self.project_dir, environment=env, role=role,
                                 allowed_skills=allowed, omp_version=self.plan.pi_version if checker is pi_runtime.check_isolation else self.plan.omp_version,
                                 cancel=self._isolation_cancel)
                after = verify_omp_home(self.omp_home) if self.omp_home is not None else []
                results[role] = _with_home_problems(result, list(dict.fromkeys(before + after)))
        except Exception as exc:  # never let the check die silently
            failure = f"Agent isolation check failed: {exc!r}"
        with self._isolation_lock:
            if recheck:
                self._isolation_rechecking.difference_update(checks)
            for checked_role in checks:
                self._isolation_results.pop(checked_role, None)
            if failure is None:
                self._isolation_results.update(results)
                summary = self._isolation_summary()
            else:
                summary = summarize_isolation({}, self.plan.omp_version)
                summary["warning"] = failure
                summary["notes"] = list(self._isolation_notes)
            self.omp_isolation = summary
            self._isolation_dirty = True
        label = f"omp isolation re-check ({', '.join(checks)})" if recheck else "omp isolation check"
        if summary["state"] == "ok":
            _log(f"{label} ok")
        elif summary["state"] != "pending":
            _log(f"WARNING {label}: {summary['warning']}")

    def _isolation_summary(self) -> dict[str, Any]:
        """The snapshot field; a role being re-checked keeps the whole summary pending (caller holds the lock)."""
        if self._isolation_rechecking:
            summary = pending_isolation(self.plan.omp_version)
            summary["roles"] = {role: dict(item) for role, item in self._isolation_results.items()
                                if role not in self._isolation_rechecking}
            summary["rechecking"] = sorted(self._isolation_rechecking)
        else:
            summary = summarize_isolation(self._isolation_results, self.plan.omp_version)
        summary["notes"] = list(self._isolation_notes)
        return summary

    def _start_isolation_recheck(self, role: str,
                                 check: tuple[list[str], dict[str, str], tuple[str, ...]]) -> None:
        """Re-run one role's isolation check off the UI loop, after any check still running."""
        with self._isolation_lock:
            self._isolation_rechecking.add(role)
            self.omp_isolation = self._isolation_summary()
            self._isolation_dirty = True
        previous = self._isolation_thread

        def run() -> None:
            if previous is not None:
                previous.join()  # each check is bounded by its own timeout and the cancel event
            self._run_isolation_check({role: check}, recheck=True)

        thread = threading.Thread(target=run, name=f"omp-isolation-recheck-{role}", daemon=True)
        self._isolation_thread = thread
        thread.start()

    def _loop(self) -> None:
        assert self.ui is not None
        while self._stop_signal is None and not self._shutdown_confirmed:
            self._tick(0.05)
        _log(f"leaving loop (signal={self._stop_signal}, shutdown={self._shutdown_confirmed})")

    def _tick(self, timeout: float) -> None:
        """One loop iteration: UI requests, pane I/O, readiness, record and state push."""
        assert self.ui is not None
        reads = [fd for pane in self.panes.values() for fd in pane.fds()]
        writes = [pane.master_fd for pane in self.panes.values()
                  if isinstance(pane, OmpPane) and pane.wants_write() and pane.master_fd >= 0]
        self.ui.poll(timeout, extra_read=reads, extra_write=writes)
        # A restart request handled above may have replaced a pane: pump the current set.
        for pane in list(self.panes.values()):
            for chunk in pane.pump():
                if getattr(chunk, "primary_only", False):
                    self.ui.primary_display(chunk)
                else:
                    self.ui.broadcast(chunk)
        if getattr(self, "_shell_tabs", None):
            for chunk in self.shell_tabs.pump():
                self.ui.primary_display(chunk)
        self._run_restart_jobs()  # C-D70 (3): the manager's restart_worker, on this loop (it owns the panes)
        self._poll_model_events()
        self._refresh_important_storage()
        if self._metadata_failures and time.monotonic() >= self._metadata_retry_at:
            self._metadata_retry_at = time.monotonic() + METADATA_RETRY
            self._write_record()  # a durable write that succeeds again reopens admission
        self._check_ready()
        if self._isolation_dirty:
            self._isolation_dirty = False
            self._write_record()
        now = time.monotonic()
        if now - self._last_state_at >= STATE_INTERVAL:
            self._last_state_at = now
            snapshot = self.snapshot()
            digest = repr(self._state_view(snapshot))
            if digest != self._last_state_digest:
                self._last_state_digest = digest
                self.ui.push_state(snapshot)

    def _check_ready(self) -> None:
        if self.phase == "ready":
            exited = self._exited_panes()
            if exited:
                self.phase, self.reason = "degraded", f"pane_exited:{','.join(exited)}"
                self._write_record()
            return
        if self.phase == "degraded":
            self._check_degraded()
            return
        if self.phase != "starting":
            return
        peers = self.bridge_state()
        if all(peers[role]["pid_matches_pane"] for role, _ in OMP_ROLES):
            self.phase, self.reason = "ready", None
            _log("ready: both agent bridges connected")
            self._write_record()
            return
        exited = self._exited_panes()
        if exited or time.monotonic() > self._ready_deadline:
            missing = [role for role, _ in OMP_ROLES if not peers[role]["pid_matches_pane"]]
            self.phase = "degraded"
            self.reason = f"pane_exited:{','.join(exited)}" if exited else f"bridge_unconnected:{','.join(missing)}"
            _log(f"degraded: {self.reason}")
            self._write_record()

    def _check_degraded(self) -> None:
        """Degraded is recomputed: ready again only when every pane lives and both bridges match."""
        exited = self._exited_panes()
        if exited:
            reason: str | None = f"pane_exited:{','.join(exited)}"
        else:
            peers = self.bridge_state()
            missing = [role for role, _ in OMP_ROLES if not peers[role]["pid_matches_pane"]]
            reason = f"bridge_unconnected:{','.join(missing)}" if missing else None
        if reason is None:
            self.phase, self.reason = "ready", None
            _log("ready again: every pane alive and both agent bridges connected")
            self._write_record()
        elif reason != self.reason:
            self.reason = reason
            _log(f"degraded: {reason}")
            self._write_record()

    def _exited_panes(self) -> list[str]:
        # A pane that exits is only reported here; an exited pane restarts on a UI request (C-D62/C-D63).
        exited = [p.pane_id.value for p in self.panes.values() if isinstance(p, OmpPane) and p.poll() is not None]
        if self.shell is not None and self.shell.exited():
            exited.append(PaneId.HOST_SHELL.value)
        return exited

    def _close(self) -> dict[str, Any]:
        self.hold.set(SHUTDOWN_HOLD)  # CW-19: nothing automatic starts from here
        if self.inbox_link is not None:
            try:
                self.inbox_link.close()
            except Exception as exc:
                _log(f"inbox link close failed: {type(exc).__name__}: {exc}")
        if self.ui is not None:
            # CW-16 O4 (C-AC-22): the confirm's answer was only queued; send it now, not after the whole close.
            self.ui.flush(SHUTDOWN_ANSWER_FLUSH)
        # CW-16 B3 F1: pin each OMP's detached children (its daemon broker) while the OMP still lives: the bound
        # run's stop fence below may end the OMPs, and their children are reparented the moment they exit.
        for pane in list(self.panes.values()):
            if isinstance(pane, OmpPane):
                try:
                    pane.scan_detached()
                except Exception as exc:
                    _log(f"detached-child scan of {pane.pane_id.value} failed: {type(exc).__name__}: {exc}")
        self._isolation_cancel.set()
        left = self._left_session_processes()  # setsid'd descendants of the host shell: shown, never signalled
        if self.watchdog is not None:
            self.watchdog.close()  # no notice is sent after this; nothing is replayed
        self._abort_restart_jobs("the backend is shutting down; the worker was not restarted")
        lifecycle = None
        if self.automation_loop is not None and self._shutdown_confirmed:
            # C-AC-22 (U2): the bound run's durable at-most-once stop fence before the panes close
            lifecycle = self.automation_loop.shutdown_bound()
        if self.automation_loop is not None:
            self.automation_loop.close()  # the tick and pause/resume threads end first; nothing is replayed
        scheduler = getattr(self, "summary_scheduler", None)
        if scheduler is not None:
            scheduler.close()  # no fresh request, bounded existing bridge dispatch settles
        if self.flow is not None:
            self.flow.close()  # the runner stops before the panes close; a run left current stays unknown
        if getattr(self, "command_stop", None) is not None:  # a backend built without __init__ (tests) has none
            self.command_stop.close()  # stop episodes are daemon threads: they stop signalling, shutdown never waits
        if self.terminal is not None:
            self.terminal.close()  # a worker command still running stays in the host shell; its wait ends
        if self._isolation_thread is not None:
            self._isolation_thread.join(ISOLATION_JOIN_TIMEOUT)
        refs = self.process_refs()
        tab_problems = self.shell_tabs.close() if getattr(self, "_shell_tabs", None) else []
        if self.ui is not None:
            self.ui.stop_accepting()
        closed: list[dict[str, Any]] = []
        registry = getattr(self, "omp_children", None) or DetachedChildren()  # tests may build a bare Backend
        # CW-16 O4: an OMP in a model turn may take seconds to abort it on SIGTERM; both OMPs get the signal at
        # once and share one grace, so the close is not one grace per OMP (each is KILLed after it as before).
        term_deadline = time.monotonic() + OMP_TERM_GRACE
        signalled: dict[PaneId, bool] = {}
        for pane in self.panes.values():
            if isinstance(pane, OmpPane):
                try:
                    pane.scan_detached()  # B3 F1: pin its detached children again right before the signal
                    signalled[pane.pane_id] = pane.terminate()
                except Exception as exc:  # close() below signals it itself
                    _log(f"SIGTERM to {pane.pane_id.value} failed: {type(exc).__name__}: {exc}")
        for pane in self.panes.values():
            try:
                if isinstance(pane, OmpPane):
                    closed.append(pane.close(max(0.0, term_deadline - time.monotonic()),
                                             signalled=signalled.get(pane.pane_id, False)))
                else:
                    closed.append(pane.close())
            except Exception as exc:  # keep closing the rest; report the failure
                closed.append({"pane": pane.pane_id.value, "error": repr(exc)})
            if isinstance(pane, OmpPane):
                registry.add(pane.take_detached())
        # CW-16 B3 F1 (C-AC-22): the OMPs' own detached children (their daemon broker ends ~1-3 s after its
        # OMP) are waited for, then only those exact processes are ended; one still alive is never verified.
        children = registry.finish()
        if self.bridge is not None:
            self.bridge.set_tool_handler(None)
            self.bridge.close()
        if self.handoffs is not None:
            self.handoffs.close()
        if self.repository is not None:
            self.repository.close()
        if self.raw_logs is not None:
            self.raw_logs.close()
        self._close_owned_raw_store()
        probe = LinuxProcessProbe()
        evidence = {name: probe.observe(ref).state for name, ref in refs.items() if name != "backend"}
        # C-AC-22: a process left running is never reported as a verified shutdown
        left_running = [item for item in left if observe(item["pid"], item["start_ticks"]) == "alive"]
        previous = self.survivors.alive()
        problems = ([f"{name}_{state}" for name, state in evidence.items() if state != "dead"]
                    + (["left_session_processes_alive"] if left_running else [])
                    + (["previous_backend_survivors_alive"] if previous else [])
                    + (["omp_detached_children_alive"] if children["alive"] else []))
        problems.extend(tab_problems)
        result = {"panes": closed, "processes": evidence,
                  "verified": not tab_problems and all(state == "dead" for state in evidence.values()) and not left_running
                  and not previous and not children["alive"],
                  "left_running": left_running, "omp_children": children,
                  "previous_survivors": [{name: item.get(name) for name in ("survivor_id", "name", "pid", "comm")}
                                         for item in previous],
                  "problems": problems, "user_confirmed": self._shutdown_confirmed,
                  "lifecycle": lifecycle}
        record = self._record()
        record.update({"phase": "stopped", "shutdown": result})
        try:
            write_private_json(self.layout.record, record)
        except OSError:
            pass
        if self.ui is not None:
            self.ui.close(result)
        return result

    # -- identity --------------------------------------------------------
    def process_refs(self) -> dict[str, ProcessRef]:
        refs: dict[str, ProcessRef] = {}
        if self.ref is not None:
            refs["backend"] = self.ref
        for pane in self.panes.values():
            if pane.ref is not None:
                refs[pane.pane_id.value] = pane.ref
        if self.shell is not None and self.shell._supervisor_ref is not None:
            refs["supervisor"] = self.shell._supervisor_ref
        for key, tab in getattr(getattr(self, "_shell_tabs", None), "extra", {}).copy().items():
            if tab.pane.ref is not None:
                refs[f"shell_{key}"] = tab.pane.ref
            supervisor = getattr(tab.pane, "_supervisor_ref", None)
            if supervisor is not None:
                refs[f"supervisor_{key}"] = supervisor
        return refs

    def _record(self) -> dict[str, Any]:
        return {"contract": {"name": ui_v1.CONTRACT_NAME, "version": ui_v1.VERSION},
                "phase": self.phase, "reason": self.reason, "data_dir": str(self.layout.root),
                "ui_socket": str(self.layout.ui_socket), "bridge_socket": str(self.layout.bridge_socket),
                "runtime_root": str(self.layout.runtime_root or self.layout.root),
                "project_id": self.project_id, "uid": os.geteuid(), "project_dir": self.project_dir,
                "omp_runtime_root": str(self.omp_home.runtime_root) if getattr(self, "omp_home", None) and self.omp_home.runtime_root else None,
                "boot_id": self.boot["boot_id"], "omp_version": self.plan.omp_version,
                "engines": self._engines(), "engine_versions": self._engine_versions(),
                "shell": {"kind": self.plan.shell.kind, "executable": self.plan.shell.executable},
                "omp_isolation": {key: self.omp_isolation.get(key) for key in
                                  ("state", "ok", "leaks", "warnings", "warning", "version_drift", "notes")},
                "processes": {name: asdict(ref) for name, ref in self.process_refs().items()},
                "restarts": [dict(item) for item in self.restarts],
                "kills": [dict(item) for item in self.kills],
                # CW-19: processes of an earlier incarnation still alive (proven again by the next start)
                "survivors": self.survivors.carried(), "survivor_stops": [dict(item) for item in self.survivor_stops],
                "startup": None if self.startup is None else {
                    "classification": self.startup.get("classification"), "at": self.startup.get("at")}}

    def _write_record(self) -> bool:
        """Fail-soft (R3): an unwritable data dir is a metadata fault (held new work), never a backend stop."""
        try:
            write_private_json(self.layout.record, self._record())
        except OSError as exc:
            self._record_error = f"{type(exc).__name__}: {exc.strerror or exc}"[:200]
            self._metadata_event("backend_record", exc)
            return False
        self._record_error = None
        if self._metadata_failures:
            state = self.boot_store.state
            if "boot_record" in self._metadata_failures and state is not None \
                    and not self.boot_store.rewrite():  # the boot state must be durable before admission opens
                return True
            self._metadata_event("backend_record", None)
        return True

    def bridge_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {"event_cursor": self.bridge.event_cursor() if self.bridge else 0}
        for role, pane_id in OMP_ROLES:
            pane = self.panes.get(pane_id)
            try:
                peer = self.bridge.peer(role, 0) if self.bridge else None
            except BridgeDisconnected:
                peer = None
            matches = bool(peer and isinstance(pane, OmpPane) and peer.pid == pane.pid)
            cached = getattr(self.bridge, "editor_state", None)
            editor_state = "unknown"
            if matches and callable(cached):
                try:
                    value = cached(role, peer)
                    if value in ("empty", "draft"):
                        editor_state = value
                except BridgeDisconnected:
                    pass
            state[role] = {"connected": peer is not None,
                           "editor_state": editor_state,
                           "session_id": peer.session_id if peer else None,
                           "generation": peer.generation if peer else None,
                           "pid": peer.pid if peer else None,
                           "pid_matches_pane": matches}
        return state

    # -- ui_v1 controller ------------------------------------------------
    def _engines(self) -> dict[str, str]:
        plan = getattr(self, "plan", None)
        return {"manager": getattr(plan, "manager_engine", "omp"),
                "worker": "pi" if getattr(plan, "pi", None) is not None else "omp"}

    def _engine_versions(self) -> dict[str, str | None]:
        return {role: self.plan.pi_version if engine == "pi" else self.plan.omp_version
                for role, engine in self._engines().items()}

    def snapshot(self) -> dict[str, Any]:
        task = self.flow.task_view() if self.flow else None
        return {"contract": {"name": ui_v1.CONTRACT_NAME, "version": ui_v1.VERSION},
                "backend": {"pid": os.getpid(), "process": ref_dict(self.ref), "session_id": os.getsid(0),
                            "data_dir": str(self.layout.root), "project_dir": self.project_dir,
                            "runtime_root": str(self.layout.runtime_root or self.layout.root),
                            "project_id": self.project_id, "uid": os.geteuid(), "boot_id": self.boot["boot_id"],
                            "omp_runtime_root": str(self.omp_home.runtime_root) if getattr(self, "omp_home", None) and self.omp_home.runtime_root else None,
                            "started_at": self.started_wall, "omp_version": self.plan.omp_version,
                            "engines": self._engines(), "engine_versions": self._engine_versions()},
                "phase": self.phase, "reason": self.reason,
                "attached": self.ui is not None and self.ui.attached is not None,
                # WBX-E1 (additive): the Hub's shared attachments; ``attached`` still means the primary (UI) attach
                "shared_attachments": len(self.ui.shared) if self.ui is not None else 0,
                "focus": self.focus.value,
                "panes": self._panes_view(task),
                "shell_tabs": self.shell_tabs.views() if isinstance(getattr(self, "shell", None), ShellPane) else [],
                "bridge": self.bridge_state(), "automation": (automation := self._automation_view()),
                "task": task,
                "worker": self.flow.worker_view() if self.flow else {"state": "idle", "task_id": None},
                "usage": self._usage_view(task, automation),
                "omp_isolation": self.omp_isolation,
                "recovery": self._recovery_view(),
                "inbox": self._inbox_view(),  # TI-10: request notices waiting for the manager
                "boot": dict(self.boot), "shutdown": {"pending": self._shutdown_token is not None},
                # CW-19 (additive): the start-up reconcile, the admission hold and the fault display
                "startup": self._startup_view(), "holds": self.hold.view(), "faults": self._faults_view(),
                "ui": dict(self.ui.stats) if self.ui else {},
                "important_logs": {**self.important_storage_status,
                                   "compatibility": self._summary_compatibility_observation(),
                                   "summary": self._summary_status()}}

    def _summary_status(self) -> dict[str, Any]:
        if self._engines()["manager"] == "pi":
            receipt = getattr(self, "_prior_summary_receipt", None) or {}
            return {"state": "disabled", "reason": "pi_summary_unverified",
                    "lastHealthy": receipt.get("entry_id"), "lastHealthyAt": receipt.get("created_at"),
                    "rawLimits": {"project_limit_bytes": DEFAULT_PROJECT_LIMIT,
                                  "run_limit_bytes": DEFAULT_PER_RUN_LIMIT,
                                  "terminal_limit_bytes": 64 * 1024 * 1024}}
        scheduler = getattr(self, "summary_scheduler", None)
        return scheduler.status() if scheduler is not None else {
            "state": "unknown", "latencySeconds": None, "newInfo": None, "usage": None, "lastHealthy": None}

    def _summary_runtime(self) -> dict[str, Any] | None:
        if self._engines()["manager"] == "pi":
            return None
        if callable(self.summary_runtime):
            return self.summary_runtime()
        if self.summary_runtime is not None:
            return None
        peer = self.bridge.peer("manager")
        runtime = self.summary_adapter.read_runtime(expected_peer=(peer.session_id, peer.generation))
        return {**runtime, "writer": {"python": sys.executable,
            "moduleRoot": str(Path(__file__).resolve().parents[2]), "dataRoot": str(self.layout.root)}}

    def _summary_compatibility_observation(self) -> dict:
        """Snapshots read the last check only; never invoke admission or hash runtime."""
        if self._engines()["manager"] == "pi":
            return {"state": "unavailable", "reason": "pi_summary_unverified", "lastCheckedAt": None}
        service = getattr(self, "summary_compatibility", None)
        observe = getattr(service, "observed_status", None)
        if callable(observe):
            return observe()
        return {"state": "unavailable", "reason": "compatibility_not_checked", "lastCheckedAt": None}

    def _summary_priority(self) -> bool:
        if self._hold_reason("manager") is not None:
            return True
        return (self.automation_loop.summary_priority()
                or self.terminal.summary_priority())

    def _summary_dispatch_ready(self) -> bool:
        # Share TaskMailbox's delivery admission briefly, never its model wait.
        from workbench.ipc.bridge_g3.mailbox import state_blockers
        lock = self.bridge.delivery_lock("manager")
        if not lock.acquire(blocking=False):
            return False
        try:
            return not state_blockers(self.bridge.probe("manager", timeout=0.1))
        except Exception:
            return False
        finally:
            lock.release()

    def _summary_authority_flags(self, subject: dict[str, Any], end: dict[str, Any] | None) -> dict[str, Any]:
        if subject["kind"] == "command":
            return {"active": self.terminal.summary_command_active(subject["id"]), "revoked": False}
        active = self.flow.active_task()
        state = self.subject_log.state(subject) if self.subject_log is not None else {}
        revision = state.get("grant_revision")
        revoked = True
        if type(revision) is int:
            with TaskRepository(self.layout.tasks) as journal:
                decisions = journal.get_decisions(subject["id"], revision)
                revoked = any(row["kind"] == "revoked" for row in decisions)
        return {"active": active is not None and active.task_id == subject["id"]
                and active.revision == revision and active.approved is True, "revoked": revoked}

    def _important_inventory(self) -> dict[str, Any]:
        """The actual catalog file count; failed observation is never one DB."""
        layout = getattr(self, "layout", None)
        result = (ImportantLogReader(layout.important_logs).status()
                  if layout is not None else {"complete": False, "unavailable": [{"reason": "not_observed"}]})
        if not result.get("complete"):
            return {"databaseCount": None, "totalPhysicalBytes": None,
                    "cleanupNeeded": None, "countState": "unknown",
                    "countUnavailable": result.get("unavailable") or []}
        return {"databaseCount": result["databaseCount"],
                "totalPhysicalBytes": result["physicalBytes"],
                "cleanupNeeded": result["cleanupNeeded"], "countState": "known"}

    def important_archive_close(self, kind: str, identity: str) -> dict[str, Any]:
        sink = self.subject_log
        if sink is None:
            raise RuntimeError("important-log storage unavailable")
        subject = {"schemaVersion": 1, "kind": kind, "id": identity}
        sink.archive_close(subject, at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                           user_confirmed=True)
        return {"state": "closed", "subject": subject,
                "note": "archival closure does not change core execution or task status"}

    def important_delete_db(self, identity: str) -> dict[str, Any]:
        catalog = self.important_catalog
        if catalog is None:
            raise RuntimeError("important-log storage unavailable")
        result = catalog.prepare_and_delete_archive(identity)
        self.important_storage_status = {**self.important_storage_status, **self._important_inventory()}
        return result

    def _new_raw_port(self) -> DisabledSegmentedRawPort | None:
        """Choose once at source start; existing source objects retain this port."""
        with self._raw_port_lock:
            injected = self.segmented_raw_port if self._owned_segmented_store is None else None
        if injected is not None:
            return injected  # Explicit disabled-store fixture injection.
        # No compatibility/policy lock is acquired under the raw-store leaf lock.
        if self._engines()["manager"] == "pi" or self.raw_rotation is None or not self.raw_rotation.admits_new_source():
            return None
        with self._raw_port_lock:
            if self.segmented_raw_port is None:
                try:
                    store = SegmentedRawStore(self.layout.raw_v2)
                    self.segmented_raw_port = DisabledSegmentedRawPort(store)
                    self._owned_segmented_store = store
                    self._raw_rotation_error = None
                except (OSError, ValueError, RuntimeError):
                    self._raw_rotation_error = "raw_store_unavailable"
                    return None
            return self.segmented_raw_port

    def _close_owned_raw_store(self) -> None:
        with getattr(self, "_raw_port_lock", nullcontext()):
            if self._owned_segmented_store is not None:
                self._owned_segmented_store.close()
                self._owned_segmented_store = None
                self.segmented_raw_port = None

    def _raw_source_query(self, kind: str, identity: str, *, offset: int, limit: int) -> dict[str, Any]:
        """Root-fixed exact read; preserve the storage result and exceptions for collectors."""
        with getattr(self, "_raw_port_lock", nullcontext()):
            return raw_query(self.layout.root, kind, identity, offset=offset, limit=limit,
                             segmented=self.segmented_raw_port)

    def raw_query(self, kind: str, identity: str, offset: int, limit: int) -> dict[str, Any]:
        try:
            return self._raw_source_query(kind, identity, offset=offset, limit=limit)
        except (OSError, ValueError, RuntimeError) as exc:
            return {"status": "unavailable", "reason": type(exc).__name__}

    def raw_status(self) -> dict[str, Any]:
        with getattr(self, "_raw_port_lock", nullcontext()):
            result = raw_usage(self.layout.root, segmented=self.segmented_raw_port)
            error = getattr(self, "_raw_rotation_error", None)
        rotation = getattr(self, "raw_rotation", None)
        if rotation is not None:
            result["rotation"] = rotation.status()
            if self._engines()["manager"] == "pi":
                result["rotation"].update(newSourcePolicy="legacy-stop", reason="pi_summary_unverified")
            result["activation"] = "enabled" if result["rotation"]["activated"] else "disabled"
            if error:
                result["rotation"]["storageError"] = error
                if result["rotation"]["newSourcePolicy"] == "segmented-v1":
                    result["rotation"].update(newSourcePolicy="legacy-stop", reason=error)
        return result

    def _startup_view(self) -> dict[str, Any] | None:
        startup = self.startup
        if startup is None:
            return None
        return {"classification": startup.get("classification"), "at": startup.get("at"),
                "previous": startup.get("previous"), "run": startup.get("run"),
                "probed": startup.get("probed"), "processes": list(startup.get("processes") or []),
                "outbox_lost": list(startup.get("outbox_lost") or []),
                "outbox_lost_count": startup.get("outbox_lost_count", 0),
                "survivors": self.survivors.views(), "survivor_stops": [dict(item) for item in self.survivor_stops],
                "notice": None if self._restart_notice is None else dict(self._restart_notice),
                "notes": list(startup.get("notes") or []),
                **({"summary": self._summary_status()} if self._engines()["manager"] == "pi" else {})}

    def _faults_view(self) -> dict[str, Any]:
        """C-AC-17/24/28: what failed and what still runs (execution and observation continue)."""
        return {"metadata": self._metadata_view(), "record_error": self._record_error,
                "model": self._model_view(), "raw_log": self._raw_log_view()}

    def _refresh_important_storage(self) -> None:
        """Observe storage health every 30 seconds without changing core admission."""
        now = time.monotonic()
        if now - self._important_storage_at < 30:
            return
        self._important_storage_at = now
        catalog = self.important_catalog
        try:
            if catalog is None:
                catalog = ImportantLogCatalog(
                    self.layout.important_logs, create=True,
                    writer_lease_timeout_s=getattr(self, "important_writer_lease_timeout_s", 0.1))
                sink = ActiveSubjectLog(catalog)
                lock = self._important_sink_lock()
                with lock:
                    self.important_catalog = catalog
                    self.subject_log = sink
                    if self.flow is not None:
                        self.flow._subject_log = sink
                    if self.terminal is not None:
                        self.terminal._subject_log = sink
                    for workflow in self._important_workflows:
                        workflow.subject_log = sink
            sink_failure = self.subject_log.last_failure if self.subject_log is not None else None
            failed = sink_failure is not None or catalog.last_status["state"] not in ("unknown", "ok", "healthy")
            recovery = catalog.recovery_probe(force=True) if failed else None
            maintenance = (catalog.maintenance_step() if recovery is None or recovery.get("state") == "healthy"
                           else None)
            health = catalog.health_snapshot()
            active = health["active"]
            maintenance_state = None if maintenance is None or maintenance.get("state") == "ok" else maintenance["state"]
            capture_unknown = bool(
                getattr(self, "_important_capture_unknown", False)
                or (self.flow and self.flow.subject_capture_unknown)
                or (getattr(self, "terminal", None) and self.terminal.subject_capture_unknown))
            self.important_storage_status = {
                "state": ("capture_unknown" if sink_failure or capture_unknown else maintenance_state or
                          (recovery or {}).get("state", "ready")),
                "active": active["dbUuid"], "logicalLiveBytes": active["logicalLiveBytes"],
                "physicalBytes": active["totalBytes"], "cleanupCandidates": active["cleanupCandidates"],
                "archiveCount": health["archiveCount"], "lastQuickCheck": active["lastQuickCheck"],
                **self._important_inventory(),
                "metadataOutsideBudget": health["operatingMetadata"],
                "subjectCaptureUnknown": capture_unknown,
                "recovery": recovery, "maintenance": maintenance, "error": sink_failure}
        except Exception as exc:
            self.important_storage_status = {"state": "unavailable", "reason": type(exc).__name__}

    def _important_sink_lock(self) -> threading.Lock:
        # Also supports the reduced backend used by storage-fault probes.
        lock = getattr(self, "_important_binding_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._important_binding_lock = lock
            self._important_workflows = weakref.WeakSet()
        return lock

    def _mark_important_capture_unknown(self) -> None:
        self._important_capture_unknown = True

    def _model_view(self) -> dict[str, Any] | None:
        return {role: dict(state) for role, state in self._model.items()} or None

    def _poll_model_events(self) -> None:
        """C-D71 (4): a model error holds that role's automatic work; its next error-free answer lifts it.

        Workbench sends no request to find out (no model cost); experiments, raw
        logs and terminal observation go on meanwhile (C-AC-17).
        """
        self._sync_model_events()
        with self._model_guard():
            effects, self._model_effects = self._model_effects, []
        for role, ok in effects:  # the run's durable record, outside any caller's lock (loop thread)
            self._model_changed(role, ok=ok)

    def _sync_model_events(self) -> None:
        """Apply the received ``model_turn_result`` events to the per-role state and hold (any thread)."""
        bridge = getattr(self, "bridge", None)
        if bridge is None:
            return
        with self._model_guard():
            self._apply_model_events(bridge)

    def _model_guard(self) -> threading.Lock:
        lock = getattr(self, "_model_lock", None)
        if lock is None:  # a backend built without __init__ (tests)
            lock = self._model_lock = threading.Lock()
            self._model_effects = []
        return lock

    def _apply_model_events(self, bridge: Any) -> None:
        try:
            self._model_cursor, events = bridge.events_after(("model_turn_result",), self._model_cursor)
        except Exception:
            return
        for event in events:
            role = event.get("role")
            if role not in ("manager", "worker"):
                continue
            current = self._model.get(role)
            if event.get("ok") is True:
                if current is not None and current.get("state") == "error":
                    self._model[role] = {"state": "ok", "since": time.time(), "recovered": True,
                                         "last_error": current.get("stop_reason")}
                    self.hold.clear(model_hold(role))
                    _log(f"model of {role} answered without error; its automatic work is admitted again")
                    self._model_effects.append((role, True))
            elif event.get("ok") is False:
                if current is None or current.get("state") != "error":
                    self._model[role] = {"state": "error", "since": time.time(),
                                         "stop_reason": str(event.get("stopReason") or "error")[:32]}
                    self.hold.set(model_hold(role), detail=self._model[role]["stop_reason"])
                    _log(f"model error in the {role} OMP ({self._model[role]['stop_reason']}); its automatic work "
                         "is held, experiments and observation continue")
                    self._model_effects.append((role, False))

    def _model_changed(self, role: str, *, ok: bool) -> None:
        loop = self.automation_loop
        if loop is not None and role == "worker":
            try:
                loop.model_changed(ok)
            except Exception:
                pass

    def _raw_log_view(self) -> dict[str, Any] | None:
        """C-AC-24: a capped or failing experiment raw log (shown only when something was not stored)."""
        loop = self.automation_loop
        status = None
        try:
            status = loop.raw_log_status() if loop is not None else None
        except Exception:
            status = None
        if status is not None:
            self._last_raw = status
        status = self._last_raw
        if not status:
            return None
        if status.get("storage_error"):
            text = (f"raw log 저장 장애({status['storage_error']}): 누락 {status.get('missing_bytes') or 0} bytes — "
                    "실행 계속")
        elif status.get("truncated") or status.get("missing_bytes"):
            limit = {"run": "run 64 MiB", "project": "프로젝트 512 MiB"}.get(status.get("cap_source"),
                                                                        str(status.get("cap_source")))
            text = f"raw log {limit} 한도 도달, 저장 중지 — 실행 계속"
        else:
            return None
        return {**status, "text": text}

    def _panes_view(self, task: dict[str, Any] | None) -> dict[str, Any]:
        """Every pane's ui_v1 info; the host shell also names the running Workbench command (``command``, CS-O10)."""
        panes = {pane_id.value: self._pane_info(pane, host=pane_id is PaneId.HOST_SHELL)
                 for pane_id, pane in self.panes.items()}
        if PaneId.HOST_SHELL.value in panes:
            panes[PaneId.HOST_SHELL.value]["command"] = self._host_command_view(task)
        return panes

    def _pane_info(self, pane: Any, *, host: bool) -> dict[str, Any]:
        """A pane's ui_v1 info; the host shell also says who operates it (``operated_by``, smoke-01 P2)."""
        info = dict(pane.info())
        if host:
            if isinstance(pane, ShellPane):
                info["host_control"] = pane.host_control.view()
            terminal = getattr(self, "terminal", None)
            try:
                info["operated_by"] = terminal.host_operator() if terminal is not None else None
            except Exception:
                info["operated_by"] = None
        return info

    def _host_command_view(self, task: dict[str, Any] | None) -> dict[str, Any] | None:
        """The Workbench command running in the host terminal (the Worker's, else the Manager's experiment command from
        the Task view), with or without a Task, as ``{command_id, owner, label, state}``; None when none runs (the UI's
        stop key, CS-O10)."""
        try:
            found = self.terminal.running_host_command() if getattr(self, "terminal", None) is not None else None
        except Exception:
            found = None
        return found if found is not None else experiment_host_command(task)

    @staticmethod
    def _state_view(snapshot: dict[str, Any]) -> dict[str, Any]:
        view = dict(snapshot)
        view["panes"] = {key: {k: v for k, v in value.items() if k != "sequence"}
                         for key, value in snapshot["panes"].items()}
        view.pop("ui", None)
        return view

    @property
    def shell_tabs(self):
        from workbench.backend.shell_tabs import ShellTabs
        if not hasattr(self, "_shell_tabs"):
            self._shell_tabs = ShellTabs(self)
        return self._shell_tabs

    def shell_tab(self, fields):
        try:
            return self.shell_tabs.request(fields)
        except (ValueError, RuntimeError, OSError, ImportError) as exc:
            detail = str(exc)
            if detail not in {"shell_busy", "shell_target_changed", "unsupported_shell_action"}:
                detail = type(exc).__name__
            raise Held(Reason.INVALID_MESSAGE, f"shell_tab refused: {detail}") from exc

    def replay(self) -> list[DisplayChunk]:
        return [chunk for pane in self.panes.values() for chunk in pane.replay()]

    def on_attach(self, size: tuple[int, int] | None) -> None:
        _log("ui attached")
        if size is not None:
            for pane in self.panes.values():
                pane.resize(*size)

    def on_detach(self) -> None:
        _log("ui detached")

    def _pane(self, pane_id: PaneId) -> Pane:
        pane = self.panes.get(pane_id)
        if pane is None:
            raise Held(Reason.PANE_UNAVAILABLE, f"{pane_id.value} is not running")
        return pane

    def _wire_shell(self, pane: ShellPane) -> ShellPane:
        """Connect a host-shell pane to the audit of user Ctrl+C (CS-07)."""
        pane.interrupt_listener = self._command_interrupted
        return pane

    def _command_interrupted(self, event: dict[str, Any]) -> None:
        """Journal one lone user Ctrl+C written to a verified Workbench command (``requested_by: user``).

        ``command_id`` is resolved from the shell's ``request_id`` (a terminal command's request id is its
        command id); an id that cannot be resolved is journaled as ``None`` and never blocks the delivery.
        """
        request_id = event.get("request_id")
        terminal = self.terminal
        try:
            command_id = request_id if terminal is not None and terminal.summary_command_active(request_id) else None
        except Exception:  # an unresolvable id is journaled as null; the record is always written
            command_id = None
        if command_id is None:  # an experiment's command: its shell request id names the run (its command_id)
            try:
                command_id = self.flow.experiment_command_for(request_id)
            except Exception:
                command_id = None
        self._journal({"type": "command_interrupt", "requested_by": "user", "command_id": command_id,
                       "pid": event["pid"], "start_ticks": event["start_ticks"],
                       "process_group": event["process_group"], "delivered": event["delivered"],
                       "input_owner": event["input_owner"], "parent_mode": event["parent_mode"],
                       "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")})

    def admit(self, pane_id: PaneId, data: bytes, kind: str) -> tuple[Reason, str] | None:
        return self._pane(pane_id).admit(data, kind)

    def resize(self, pane_id: PaneId | None, rows: int, cols: int) -> None:
        targets = self.panes.values() if pane_id is None else [self._pane(pane_id)]
        for pane in targets:
            pane.resize(rows, cols)

    def set_focus(self, pane_id: PaneId) -> None:
        self._pane(pane_id)
        self.focus = pane_id

    def _shell_action(self, action: str, *args: Any) -> dict[str, Any]:
        if self.shell is None:
            raise Held(Reason.PANE_UNAVAILABLE, "host shell is not running")
        if self.shell.exited():
            raise Held(Reason.PANE_UNAVAILABLE, "host shell has exited; restart it first")
        try:
            return getattr(self.shell, action)(*args)
        except UnsafeShellState as exc:
            reason = Reason.HANDOFF_HELD if action == "handoff" else Reason.TAKEOVER_HELD
            raise Held(reason, str(exc)) from exc
        except OSError as exc:
            raise Held(Reason.INPUT_TARGET_UNKNOWN, f"shell control unavailable: {exc}") from exc

    def decide_host_commands(self, approval_id: str, approve: bool) -> dict[str, Any]:
        raise Held(Reason.HOST_SHELL_AUTOMATION, "approval_not_required")

    def set_host_executor(self, executor: str, epoch: str) -> dict[str, Any]:
        if self.shell is None or self.shell.exited():
            raise Held(Reason.PANE_UNAVAILABLE, "Host unavailable")
        try:
            return self.shell.host_control.select(executor, epoch)
        except ValueError as exc:
            raise Held(Reason.HOST_SHELL_AUTOMATION, str(exc)) from exc

    def takeover_request(self) -> dict[str, Any]:
        return self._shell_action("request_takeover")

    def takeover_confirm(self) -> dict[str, Any]:
        return self._shell_action("confirm_takeover")

    def takeover_current(self, target: dict[str, Any]) -> dict[str, Any]:
        return self._shell_action("takeover_current", target)

    def handoff(self) -> dict[str, Any]:
        return self._shell_action("handoff")

    def _local_shells(self):
        if self.shell is not None:
            yield "main", self.shell
        for key, tab in getattr(getattr(self, "_shell_tabs", None), "extra", {}).copy().items():
            if tab.kind == "local":
                yield key, tab.pane

    def _active_work(self) -> list[dict[str, Any]]:
        active: list[dict[str, Any]] = []
        for key, shell in self._local_shells():
            if shell.exited():
                continue
            first = len(active)
            observed = shell.shutdown_work()
            state = shell.shell_state()
            if observed['processes']:
                active.append({'kind': 'shell_jobs', 'foreground_group': observed['foreground_group'],
                               'processes': observed['processes']})
            if observed['unknown']:
                active.append({'kind': 'shell_unknown', 'detail': 'host shell work identity is not provable'})
            if state["request_id"] is not None and state["phase"] not in {"control_returned"}:
                active.append({"kind": "shell_request", "request_id": state["request_id"], "phase": state["phase"]})
            if state["parent_mode"] == "manual_foreground":
                active.append({"kind": "shell_foreground", "detail": "a manual program is in the foreground"})
            if key != "main":
                for entry in active[first:]:
                    entry.update(shell_id=key, generation=shell.generation)
        if getattr(self, "_shell_tabs", None):
            active.extend(self.shell_tabs.shutdown_work())
        for role, _ in OMP_ROLES:
            try:
                idle = self.bridge.probe(role, timeout=0.5).get("idle") if self.bridge else None
            except (MailboxError, OSError, TimeoutError):
                idle = None
            if idle is not True:
                active.append({"kind": "omp_turn", "role": role, "idle": idle})
        automation = self._automation_view()
        if automation.get("state") not in {"not_configured", "idle", "paused", "cancelled"}:
            active.append({"kind": "automation", "state": automation.get("state")})
        if self.flow and hasattr(self.flow, "shutdown_runs"):
            active.extend(self.flow.shutdown_runs())
        elif self.flow:
            task = self.flow.task_view()
            if task is not None and task.get("run_id") is not None:
                active.append({"kind": "task_run", "task_id": task["task_id"], "run_id": task["run_id"]})
        # CW-19: processes the previous backend left running are listed; Workbench never ends them itself
        for item in self.survivors.alive():
            active.append({"kind": "previous_survivor", "survivor_id": item["survivor_id"], "name": item["name"],
                           "pid": item["pid"], "comm": item.get("comm"), "stoppable": item["stoppable"],
                           "note": "left running by the previous backend; not ended by this shutdown"})
        for item in self._left_session_processes():
            active.append({"kind": "left_session", "pid": item["pid"], "session": item.get("session"),
                           "note": "a host-shell descendant in another session; not ended by this shutdown"})
        return active

    def _left_session_processes(self) -> list[dict[str, Any]]:
        """Descendants of the live host shell that moved to another session (setsid), with their start ticks."""
        shell = self.shell
        if shell is None or shell.exited():
            return []
        try:
            with shell.io_lock:
                left = shell._left_session()
        except Exception:
            return []
        found = []
        for item in left:
            ref = process_ref("left_session", item["pid"])
            if ref is not None:
                found.append({**item, "start_ticks": ref.start_ticks})
        return found

    def _shutdown_work_signature(self, active: list[dict[str, Any]], processes: dict) -> str:
        # shutdown hold의 정상 tick은 같은 experiment를 active -> held로
        # 표시한다. 표시 상태 대신 run identity를 결합하고 나머지는 대조한다.
        work = [{**item, 'state': 'active'} if item.get('kind') == 'automation'
                and item.get('state') == 'held' else item for item in active]
        run = self._automation_view().get('run')
        identity = None if run is None else {key: run.get(key) for key in
                                            ('kind', 'task_id', 'revision', 'run_id')}
        return json.dumps({'active': work, 'automation_run': identity, 'processes': processes}, sort_keys=True)

    def shutdown_request(self) -> dict[str, Any]:
        token = uuid4().hex
        active = self._active_work()
        processes = {name: asdict(ref) for name, ref in self.process_refs().items()}
        self._shutdown_signature = self._shutdown_work_signature(active, processes)
        self._shutdown_token = (token, time.monotonic() + SHUTDOWN_TOKEN_TTL)
        return {"token": token, "active": active, "expires_in": SHUTDOWN_TOKEN_TTL,
                "processes": processes, "scope_bound": True}

    def shutdown_confirm(self, token: str) -> dict[str, Any]:
        if self._shutdown_token is None:
            raise Held(Reason.SHUTDOWN_NOT_REQUESTED, "request shutdown first")
        expected, expires = self._shutdown_token
        if token != expected or time.monotonic() > expires:
            self._shutdown_token = None
            raise Held(Reason.SHUTDOWN_TOKEN_MISMATCH, "shutdown token is stale or unknown; request again")
        # 동의한 뒤 새 자동 작업을 먼저 막고, 표시한 작업·process를 다시
        # 대조한다. 불일치 시 이 요청이 추가한 hold만 해제하고 거절한다.
        added = self.hold.set(SHUTDOWN_HOLD)
        current = self._shutdown_work_signature(self._active_work(),
            {name: asdict(ref) for name, ref in self.process_refs().items()})
        if current != self._shutdown_signature:
            if added:
                self.hold.clear(SHUTDOWN_HOLD)
            self._shutdown_token = None
            raise Held(Reason.SHUTDOWN_TOKEN_MISMATCH, 'work/process identity changed; request shutdown again')
        self._shutdown_confirmed = True
        _log("shutdown confirmed by UI")
        # The result follows in the CLOSING frame; the client waits for it up to this bound (CW-16 O4).
        return {"shutting_down": True, "result_deadline": SHUTDOWN_RESULT_DEADLINE}

    def confirm_boot(self, boot_id: str) -> dict[str, Any]:
        """C-AC-23 / C-D58: the CLI ``confirm-boot``; durable first, then the hold is lifted."""
        state = self.boot_store.state
        if state is None or not state.pending:
            raise Held(Reason.BOOT_CONFIRMATION_NOT_REQUIRED, "no boot confirmation is pending")
        if state.current is None or boot_id != state.current or boot_id != self.boot_store.current_boot():
            raise Held(Reason.BOOT_ID_MISMATCH, "boot id does not match the current boot")
        try:
            confirmed = self.boot_store.confirm(boot_id)
        except (OSError, ValueError) as exc:
            self._metadata_event("boot_record", exc if isinstance(exc, OSError) else OSError(str(exc)))
            raise Held(Reason.BOOT_CONFIRMATION_NOT_SAVED,
                       f"the confirmation could not be stored ({exc}); automatic work stays held") from exc
        self.boot = confirmed.view()
        self.hold.clear(BOOT_HOLD)
        _log(f"boot {boot_id} confirmed by the user; Workbench automatic work is admitted again")
        self._write_record()
        return {"boot": dict(self.boot)}

    def _shutting_down(self) -> bool:
        return self._shutdown_confirmed or self._stop_signal is not None

    def restart_pane(self, pane_id: PaneId) -> dict[str, Any]:
        """Start a new session in an exited pane (OMP: C-D62, host shell: C-D63).

        Only a pane whose process was reaped is replaced; a live pane and the
        backend are never signalled. Requests are serialised; a spawn failure
        leaves the exited pane in place with the reason.
        """
        if self._shutting_down():
            raise Held(Reason.BACKEND_SHUTDOWN, "the backend is shutting down; panes are not restarted")
        if pane_id is PaneId.HOST_SHELL:
            return self._restart_shell()
        pane, launch = self.panes.get(pane_id), self._launch.get(pane_id)
        if not isinstance(pane, OmpPane) or launch is None:
            raise Held(Reason.PANE_UNAVAILABLE, f"{pane_id.value} has no OMP pane in this backend")
        if not self._restart_lock.acquire(blocking=False):
            raise Held(Reason.RESTART_IN_PROGRESS, "another OMP pane restart is being set up; try again")
        try:
            if pane.poll() is None:
                raise Held(Reason.PANE_ALIVE,
                           f"{pane_id.value} OMP is still running; only an exited OMP pane is restarted")
            with self._isolation_lock:
                rechecking = launch["role"] in self._isolation_rechecking
            if rechecking:
                raise Held(Reason.RESTART_IN_PROGRESS,
                           f"{pane_id.value} was just restarted and its isolation re-check is still running")
            return self._respawn(pane_id, pane, launch,
                                 cause={"cause": "user_restart", "requester": "user", "reason": None})
        finally:
            self._restart_lock.release()

    def _respawn(self, pane_id: PaneId, old: OmpPane, launch: dict[str, Any], *,
                 cause: dict[str, Any] | None = None, close_grace: float = 3.0) -> dict[str, Any]:
        role = launch["role"]
        cause = dict(cause or {"cause": "user_restart", "requester": "user", "reason": None})
        previous = {"process": ref_dict(old.ref), "session_id": old.session_id, "generation": old.generation,
                    "exit_status": old.returncode}
        count = (old.restart or {}).get("count", 0)
        try:
            # The same Workbench OMP home (config.yml rewritten, auth link repaired) and the
            # same per-role overlay content as at start-up, at the paths the argv/env name.
            if self.omp_home is not None:
                self._prepare_omp_home()
            if self._engines()[role] == "pi":
                pi_home = pi_runtime.prepare_home(self.layout.root, self.environment, role=role)
                pi_runtime.check_auth(self.plan, pi_home, self.environment, role=role)
                self._verify_pi_launch(role, launch["check"])
            else:
                write_role_overlay(self.layout.root, role, launch["overlay"])
            # The exited OMP is reaped: release its PTY and any members left in its own session.
            # A member that cannot be signalled (EPERM) is reported, never a restart failure.
            # C-D70 (3): a live worker OMP asked to end by restart_worker is KILLed here with its session.
            previous["survivors"] = old.close(grace=close_grace)["survivors"]
            self.omp_children.add(old.take_detached())  # CW-16 B3 F1: accounted for at the full shutdown
            previous["exit_status"] = old.returncode
            child_env = dict(launch["env"])
            if child_env.get("WORKBENCH_AGENT_ENGINE") == "pi":
                child_env["WORKBENCH_G3_GENERATION"] = str(old.generation + 1)
                launch["env"] = child_env
            new = OmpPane(pane_id, role, launch["command"], child_env, cwd=self.project_dir,
                          size=old.size, generation=old.generation + 1)
        except Exception as exc:  # the pane stays exited with the reason; the backend keeps running
            detail = f"could not start a new {role} {self._engines()[role]}: {exc}"
            old.restart = {"state": "failed", "count": count, "at": time.time(), "error": detail,
                           "previous": previous, **cause}
            _log(f"restart of {pane_id.value} failed: {exc!r}")
            self._write_record()
            raise Held(Reason.RESTART_FAILED, detail) from exc
        entry = {"pane": pane_id.value, "at": time.time(), "previous": previous,
                 "process": ref_dict(new.ref), "session_id": new.session_id, "generation": new.generation, **cause}
        new.restart = {"state": "restarted", "count": count + 1, "at": entry["at"], "error": None,
                       "previous": previous, **cause}
        self.panes[pane_id] = new
        self.restarts = (self.restarts + [entry])[-RESTART_HISTORY:]
        _log(f"restarted {pane_id.value}: pid {new.pid} (was {previous['process']}, exit {old.returncode}, "
             f"requested by {cause.get('requester')})")
        # Ready again only after the new OMP registers with its own pid (see _check_degraded).
        self.phase = "degraded"
        self._check_degraded()
        self._write_record()
        if self._engines()[role] == "omp":
            self._start_isolation_recheck(role, launch["check"])
        return {"pane": pane_id.value, "restarted": True, "process": ref_dict(new.ref),
                "session_id": new.session_id, "generation": new.generation,
                "survivors": previous["survivors"]}

    def _restart_shell(self) -> dict[str, Any]:
        old = self.shell
        if old is None or self._shell_env is None:
            raise Held(Reason.PANE_UNAVAILABLE, "host_shell has no shell pane in this backend")
        if not self._shell_lock.acquire(blocking=False):
            raise Held(Reason.RESTART_IN_PROGRESS, "a host shell kill or restart is in progress; try again")
        try:
            if not old.exited():
                raise Held(Reason.PANE_ALIVE, "the host shell is still running; only an exited host shell "
                                              "is restarted")
            previous = {"process": ref_dict(old.ref), "session_id": old.session_id, "generation": old.generation,
                        "exit_status": old.returncode, "input_owner": old.state["input_owner"],
                        "manager_command": None if old.closed_request is None else dict(old.closed_request)}
            count = (old.restart or {}).get("count", 0)
            try:
                # Members left in the exited shell's session were pinned when it exited; one that
                # cannot be signalled (EPERM) is reported and the new shell still starts.
                previous["survivors"] = old.close()["survivors"]
                if self._shell_cwd is not None and os.getcwd() != self._shell_cwd:
                    os.chdir(self._shell_cwd)  # the shell starts in the backend's start-up cwd
                new = self._wire_shell(ShellPane(self.plan.shell, dict(self._shell_env), size=old.size,
                                                 generation=old.generation + 1))
            except Exception as exc:  # the pane stays exited with the reason; the backend keeps running
                detail = f"could not start a new host shell: {exc}"
                old.restart = {"state": "failed", "count": count, "at": time.time(), "error": detail,
                               "previous": previous}
                _log(f"restart of host_shell failed: {exc!r}")
                self._write_record()
                raise Held(Reason.RESTART_FAILED, detail) from exc
            entry = {"pane": PaneId.HOST_SHELL.value, "at": time.time(), "previous": previous,
                     "process": ref_dict(new.ref), "session_id": new.session_id, "generation": new.generation}
            new.restart = {"state": "restarted", "count": count + 1, "at": entry["at"], "error": None,
                           "previous": previous}
            self.shell = new
            self.panes[PaneId.HOST_SHELL] = new
            self.restarts = (self.restarts + [entry])[-RESTART_HISTORY:]
            _log(f"restarted host_shell: pid {new.pid} (was {previous['process']}, exit {old.returncode})")
            if self.phase == "degraded":
                self._check_degraded()
            self._write_record()
            return {"pane": PaneId.HOST_SHELL.value, "restarted": True, "process": ref_dict(new.ref),
                    "session_id": new.session_id, "generation": new.generation,
                    "input_owner": new.state["input_owner"], "survivors": previous["survivors"]}
        finally:
            self._shell_lock.release()

    def kill_pane(self, pane_id: PaneId) -> dict[str, Any]:
        """Force-kill the host shell and the members of its session at once (C-D63).

        The UI has already asked the user to confirm; this executes on the
        request whatever the input owner is. OMP panes and the backend are never
        signalled; a manager command in flight is closed as unknown.
        """
        if self._shutting_down():
            raise Held(Reason.BACKEND_SHUTDOWN, "the backend is shutting down; the host shell is closed with it")
        if pane_id is not PaneId.HOST_SHELL:
            raise Held(Reason.PANE_NOT_KILLABLE,
                       f"only the host shell can be force-killed; {pane_id.value} ends through the OMP itself")
        shell = self.shell
        if shell is None:
            raise Held(Reason.PANE_UNAVAILABLE, "host_shell has no shell pane in this backend")
        if not self._shell_lock.acquire(blocking=False):
            raise Held(Reason.KILL_IN_PROGRESS, "a host shell kill or restart is in progress; try again")
        try:
            if shell.exited():
                raise Held(Reason.PANE_EXITED, "the host shell has already exited; restart it instead")
            try:
                result = shell.kill()
            except UnsafeShellState as exc:
                if shell.exited():
                    raise Held(Reason.PANE_EXITED, f"the host shell exited meanwhile: {exc}") from exc
                raise Held(Reason.KILL_FAILED, str(exc)) from exc
            except OSError as exc:  # never into the backend loop; the shell stays as it is
                _log(f"force-kill of host_shell failed: {exc!r}")
                raise Held(Reason.KILL_FAILED, f"host shell kill failed: {type(exc).__name__}: {exc}") from exc
            entry = {"pane": PaneId.HOST_SHELL.value, "at": result["at"], "process": result["process"],
                     "session_id": result["session_id"], "generation": result["generation"],
                     "input_owner": result["input_owner"], "manager_command": result["manager_command"],
                     "exit_status": result["exit_status"], "survivors": result["survivors"],
                     "left_session": result["left_session"]}
            self.kills = (self.kills + [entry])[-RESTART_HISTORY:]
            _log(f"force-killed host_shell pid {shell.pid} (owner {result['input_owner']}, "
                 f"manager command {result['manager_command']}, survivors {result['survivors']})")
            self._check_ready()
            self._write_record()
            return result
        finally:
            self._shell_lock.release()

    def stop_command(self, command_id: str) -> dict[str, Any]:
        """The user's stop of one Workbench command (CS-O10): ``requested_by: user``, the same escalation and the
        same final result as the Manager's stop. Waits up to the stop call time (about 25 s), so the UI server runs
        it off its loop; a stale id gets the service's not_found / already_exited answer and no signal."""
        if self.command_stop is None:
            return {"status": "refused", "reason": "command_stop_unavailable", "command_id": command_id,
                    "requested_by": "user"}
        return self.command_stop.stop("user", command_id, reason="user stop")

    # -- ports for later tickets (CW-18/CW-19) ----------------------------
    # -- CW-18 automation: one paused source for HandoffService, TaskFlow and AutomationState ----
    def _automation_paused(self) -> bool:
        if self.automation_loop is not None:
            return self.automation_loop.paused()
        return self.automation.get("state") == "paused"

    def _usage_view(self, task: Mapping[str, Any] | None, automation: Mapping[str, Any]) -> dict[str, Any]:
        """C-AC-21 (CW-16 D-B2-3): what the current Task's runs and reviews used, and model usage when known.

        Run/retry counts come from the Task, the review count from the bound run's 60 s reviews; model tokens
        are ``unknown`` unless a source reported them (never shown as a fixed value).
        """
        task = task if isinstance(task, Mapping) else {}
        runs, limit = task.get("runs_started"), task.get("retry_limit")
        runs = runs if type(runs) is int else None
        review = automation.get("review") if isinstance(automation.get("review"), Mapping) else {}
        reviews = review.get("review_count") if review.get("applies") is True else None
        model = {"tokens_observed": "unknown", "tokens_estimated": "unknown"}
        if self.automation_loop is not None:
            model.update(self.automation_loop.usage())
        return {"task_id": task.get("task_id"), "runs_started": runs,
                "retries_used": None if runs is None else max(0, runs - 1),
                "retry_limit": limit if type(limit) is int else None,
                "review_count": reviews if type(reviews) is int else None, "model": model,
                "model_known": any(type(value) is int for value in model.values())}

    def _automation_view(self) -> dict[str, Any]:
        """The ui_v1 ``automation`` state: the controller's (U3) once bound, else the backend's own."""
        if self.automation_loop is not None:
            return self.automation_loop.status()
        return dict(self.automation)

    def _handoff_mailbox(self) -> tuple[TaskMailbox, Any]:
        """Runs on the handoff outbox thread: SQLite connections are bound to their thread."""
        repository = TaskRepository(self.layout.tasks)
        return TaskMailbox(repository, self.bridge), repository.close

    def _tool_request(self, peer: Any, request: dict[str, Any]) -> dict[str, Any]:
        """Bridge tool requests: the worker's ``terminal`` (C-D68) waits for its command; the manager's
        ``restart_worker`` and ``workbench_status`` (C-D70) are answered here; the rest is handoffs."""
        tool = request.get("tool")
        if tool == "workbench_records":
            return RecordService(self.layout, project_dir=self.project_dir).handle(peer.role, request)
        if tool == "workbench_logs":
            return self._workbench_logs_tool(peer, request)
        if tool == "workbench_inbox":
            return self._workbench_inbox_tool(peer, request)
        watchdog = getattr(self, "watchdog", None)  # a backend built without __init__ (tests) has none
        if watchdog is not None and getattr(peer.role, "value", peer.role) == "worker" \
                and tool in (TERMINAL_TOOL, "to_manager"):
            watchdog.worker_acted(str(tool))  # C-D70 (1): the worker acted; its status checks start over
        if tool in (RESTART_WORKER_TOOL, STATUS_TOOL, STOP_SURVIVOR_TOOL, STOP_COMMAND_TOOL):
            return self._recovery_tool(peer, request)
        if request.get("tool") in (TERMINAL_TOOL, ABANDON_TOOL):
            terminal = self.terminal
            if terminal is None:
                return {"status": "rejected", "reason": "terminal_unavailable"}
            if request.get("tool") == ABANDON_TOOL:  # C-D68 (8): a terminal call stopped waiting
                if getattr(self, "_shell_tabs", None):
                    terminal = self.shell_tabs.waiter(peer, request, abandon=True) or terminal
                return terminal.abandon(peer.role, request)
            args = request.get("args")
            if isinstance(args, dict) and isinstance(getattr(self, "shell", None), ShellPane):
                return self.shell_tabs.route(peer, request)
            if isinstance(args, dict) and args.get("observe") is True:
                return self._observe_host(peer, request)
            return terminal.handle(peer.role, request)
        return self.handoffs.handle(peer.role, request)

    def _host_call(self, peer: Any, request: dict[str, Any], terminal: TerminalService, *, pane=None) -> dict[str, Any]:
        from workbench.backend.host_control import HostAccess

        args = request["args"]
        if self._bridge_peer(peer.role) is not peer or (peer.session_id, peer.generation) != (
                request.get("session_id"), request.get("generation")):
            return {"status": "rejected", "reason": "host_session_changed"}
        fields = {k: v for k, v in args.items() if k in ("command", "stop") or v not in (None, "", [], False)}
        if "commands" in fields:
            return {"status": "rejected", "reason": "approval_not_required"}
        if not fields.get("command"):
            return terminal.handle(peer.role, request, host_access=True)
        try:
            access = HostAccess.capture(self, peer, request, pane=pane)
            if not isinstance(fields.get("command"), str):
                raise ValueError("invalid_command")
            access.authorize(fields["command"])
        except ValueError as exc:
            return {"status": "rejected", "reason": str(exc)}
        except Exception:
            return {"status": "rejected", "reason": "host_scope_unavailable"}
        return terminal.handle(peer.role, request, host_access=access)

    def _observe_host(self, peer: Any, request: dict[str, Any], *, pane=None) -> dict[str, Any]:
        """Read the permitted PTY copy without touching terminal result delivery or the journal."""
        args = request["args"]
        if set(args) - {"observe", "cursor", "command", "stop", "epoch", "commands"} or any(
                args.get(name) not in (None, "", []) for name in ("command", "stop", "commands")):
            return {"status": "rejected", "reason": "invalid_arguments"}
        role = ActorRole(peer.role)
        shell = self.shell if pane is None else pane
        if (role not in (ActorRole.WORKER, ActorRole.MANAGER) or shell is None or shell.exited()
                or self._bridge_peer(role) is not peer or peer.session_id != request.get("session_id")
                or peer.generation != request.get("generation")):
            return {"status": "rejected", "reason": "host_session_changed"}
        sensitive = self._sensitive_values()
        with shell.io_lock:
            if (pane is None and self.shell is not shell or self._bridge_peer(role) is not peer
                    or getattr(shell, "tab_closed", False)):
                return {"status": "rejected", "reason": "host_session_changed"}
            return shell.host_control.observe(role.value, args, self.ui.attached is not None, sensitive)

    def _inbox_call(self, op: str, **fields: Any) -> Any:
        """One hub_v1 call over this backend's Hub link (``unavailable`` while there is none)."""
        from workbench.backend.inbox_link import LinkResult
        link = getattr(self, "inbox_link", None)
        if link is None:
            return LinkResult("unavailable", "no_link")
        return link.call(op, **fields)

    def _workbench_inbox_tool(self, peer: Any, request: dict[str, Any]) -> dict[str, Any]:
        """Task Inbox (TI-11): the manager's ``workbench_inbox`` over this backend's hub_v1 link (this project only).
        Reads start no model and send nothing to an OMP (P2-AC-06)."""
        from workbench.backend.inbox_link import manager_inbox_tool
        parsed = HandoffService._parse(peer.role, request)
        if isinstance(parsed, dict):
            return parsed
        if parsed.role is not ActorRole.MANAGER:
            return rejected("tool_not_allowed_for_role")
        return manager_inbox_tool(getattr(self, "inbox_link", None), parsed.args)

    def _workbench_logs_tool(self, peer: Any, request: dict[str, Any]) -> dict[str, Any]:
        """Read-only bridge port; mutation never enters through an agent tool."""
        parsed = HandoffService._parse(peer.role, request)
        if isinstance(parsed, dict):
            return parsed
        args = parsed.args
        base = {"action", "subject_kind", "subject_id", "limit", "page"}
        if (type(args) is not dict or not base <= set(args)
                or set(args) - base - {"offset", "length"}
                or args["action"] not in ("status", "list", "show", "raw", "raw-status")):
            return rejected("invalid_arguments")
        action, limit, page = args["action"], args["limit"], args["page"]
        if action in ("raw", "raw-status"):
            if limit is not None or page is not None:
                return rejected("invalid_arguments")
            if action == "raw-status":
                if args["subject_kind"] is not None or args["subject_id"] is not None:
                    return rejected("invalid_arguments")
                return {"status": "ok", "data": self.raw_status()}
            if args["subject_kind"] not in ("run", "command"):
                return rejected("invalid_arguments")
            offset, length = args.get("offset"), args.get("length")
            if (type(offset) is not int or offset < 0 or type(length) is not int
                    or not 1 <= length <= 128 * 1024):
                return rejected("invalid_arguments")
            try:
                result = self._raw_source_query(args["subject_kind"], args["subject_id"], offset=offset, limit=length)
            except (OSError, ValueError, RuntimeError) as exc:
                return {"status": "unavailable", "reason": type(exc).__name__}
            answer = {"status": "ok" if result.get("status") == "available" else "partial", "data": result}
            if len(json.dumps(answer, ensure_ascii=False).encode("utf-8")) > 900_000:
                return {"status": "unavailable", "reason": "bridge_response_bound"}
            return answer
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 10):
            return rejected("invalid_arguments")
        if page is not None and (type(page) is not str or not 1 <= len(page) <= 512):
            return rejected("invalid_arguments")
        if action != "show" and (args["subject_kind"] is not None or args["subject_id"] is not None):
            return rejected("invalid_arguments")
        if action == "status" and (limit is not None or page is not None):
            return rejected("invalid_arguments")
        try:
            reader = ImportantLogReader(self.layout.important_logs)
            if action == "status":
                result = reader.status()
            elif action == "list":
                result = reader.list_subjects(limit=limit or 10, after=page)
            else:
                subject = parse_subject_ref({"schemaVersion": 1, "kind": args["subject_kind"],
                                             "id": args["subject_id"]})
                result = reader.show(subject, limit=limit or 10, after=page)
        except (OSError, ValueError, RuntimeError) as exc:
            return {"status": "unavailable", "reason": type(exc).__name__}
        answer = {"status": "ok" if result.get("complete") else "partial", "data": result}
        if len(json.dumps(answer, ensure_ascii=False).encode("utf-8")) > 900_000:
            return {"status": "unavailable", "reason": "bridge_response_bound",
                    "detail": "Use the CLI to inspect this page"}
        return answer

    def _bridge_peer_gone(self, peer: Any) -> None:
        """A bridge session ended (closed or replaced): its waiting terminal calls are dropped (review-02 P3 (3))."""
        terminal = self.terminal
        if terminal is not None:
            terminal.peer_gone(peer.role, peer.session_id, peer.generation)
            for tab in getattr(getattr(self, "_shell_tabs", None), "extra", {}).copy().values():
                if tab.terminal:
                    tab.terminal.peer_gone(peer.role, peer.session_id, peer.generation)

    def _tool_result_undelivered(self, peer: Any, request: dict[str, Any]) -> None:
        """A tool result the bridge could not write to its session (p27-cd68-fix-01 P2-1).

        Only ``terminal`` cares: that call did not get its command's result, so
        the completion notice is still sent.
        """
        terminal = self.terminal
        if request.get("tool") == TERMINAL_TOOL and terminal is not None:
            if getattr(self, "_shell_tabs", None):
                terminal = self.shell_tabs.waiter(peer, request) or terminal
            terminal.undelivered(peer.role, request)

    def _worker_notice(self, notice: Any) -> str:
        """C-D68 (8): one Workbench notice to the worker OMP; see ``_notice``."""
        return self._notice(ActorRole.WORKER, notice)

    def _notice(self, role: Any, notice: Any, *, expected_session=None) -> str:
        """C-D68 (8), C-D70: one Workbench notice to the ``role`` OMP (the bridge ``notice`` frame).

        It holds the worker's delivery lock, which every mailbox delivery (a
        handoff, a workflow stage, an experiment's periodic review) holds until
        the worker's turn ends, so a notice never goes into the same turn. The
        bridge sends it only to an idle, unpaused worker. ``delivered``,
        ``deferred`` (busy: try again), ``paused``, ``not_connected`` (nothing
        sent), ``unknown`` (it may have been sent: never resent) or ``rejected``.
        """
        bridge = self.bridge
        role = role if isinstance(role, ActorRole) else ActorRole(role)
        # CW-19: a notice is automatic work; held like a pause (the sender tries it again, never twice).
        if self._hold_reason(role) is not None or (getattr(self, "automation_loop", None) is not None
                                                   and self._automation_paused()):
            return "paused"
        try:
            peer = bridge.peer(role, 0)
        except (BridgeDisconnected, MailboxError):
            return "not_connected"
        if expected_session is not None and expected_session != (peer.session_id, peer.generation):
            return "expired"
        lock = bridge.delivery_lock(role)
        if not lock.acquire(timeout=NOTICE_LOCK_WAIT):
            return "deferred"  # a delivery to this OMP is in progress: its turn
        try:
            ack = bridge.request(role, {"kind": "notice", "notice": dict(notice)}, timeout=5.0,
                                 expected_peer=(peer.session_id, peer.generation))
        except Exception:
            return "unknown"
        finally:
            lock.release()
        status = ack.get("status") if isinstance(ack, dict) else None
        if status in ("api_accepted", "duplicate_api_accepted"):
            return "delivered"
        if status == "deferred":
            return "paused" if ack.get("reason") == "paused" else "deferred"
        if status == "unknown_no_replay":
            return "unknown"
        return "rejected"

    # -- C-D70: the watchdog, restart_worker and workbench_status ----------------------------
    def _worker_session_key(self) -> tuple[str, int] | None:
        peer = self._bridge_peer(ActorRole.WORKER)
        return None if peer is None else (peer.session_id, peer.generation)

    def _done_target(self, started: dict[str, Any]) -> str:
        """``manager`` for a command a previous worker session started whose Task has not been re-delivered to the
        current worker session (p27-cd70-02 Q3), else ``worker``."""
        current = self._worker_session_key()
        session = (started.get("session_id"), started.get("generation"))
        if current is None or session == tuple(current):
            return "worker"
        task_id = started.get("task_id")
        if task_id is not None and self.flow is not None and self.flow.task_session(task_id) == list(current):
            return "worker"  # re-delivered: the current worker has the Task
        return "manager"

    def _probe(self, role: Any) -> dict[str, Any] | None:
        try:
            return self.bridge.probe(role, timeout=1.0) if self.bridge is not None else None
        except (MailboxError, OSError, TimeoutError):
            return None

    def _worker_turns(self, cursor: int) -> tuple[int, int]:
        if self.bridge is None:
            return cursor, 0
        return self.bridge.events_since(ActorRole.WORKER, WATCH_EVENTS, cursor)

    def _make_watchdog(self) -> Watchdog:
        handoffs, flow, terminal = self.handoffs, self.flow, self.terminal
        return Watchdog(WatchPorts(
            task=flow.watch_view, task_summary=flow.task_view, worker_state=flow.worker_view,
            peer=self._bridge_peer, probe=self._probe, turns=self._worker_turns,
            terminal=terminal.watch_state, outbox_busy=handoffs.lane_busy, reports=handoffs.report_entries,
            requeue=lambda: handoffs.requeue_for_new_session(ActorRole.MANAGER), paused=self._automation_paused,
            notify=self._notice, restart_cause=self._restart_cause, journal=handoffs.record))

    def _recovery_view(self) -> dict[str, Any] | None:
        """ui_v1 ``recovery`` (C-D70, additive)."""
        watchdog = self.watchdog
        if watchdog is None:
            return None
        try:
            return watchdog.view()
        except Exception:
            return None

    def _restart_cause(self, peer: Any) -> dict[str, Any]:
        """Why the worker OMP with this bridge peer is a new session (for the worker_restarted notice)."""
        pid = getattr(peer, "pid", None)
        if pid not in self._causes_reported:
            for entry in reversed(self.restarts):
                if entry.get("pane") == PaneId.WORKER_OMP.value and (entry.get("process") or {}).get("pid") == pid:
                    self._causes_reported.add(pid)
                    return {"cause": entry.get("cause") or "user_restart", "requester": entry.get("requester"),
                            "reason": entry.get("reason"), "at": entry.get("at")}
        pane = self.panes.get(PaneId.WORKER_OMP)
        if isinstance(pane, OmpPane) and pane.pid == pid:
            return {"cause": "omp_new_session", "requester": None, "reason": None}  # same process, new session
        return {"cause": "unknown", "requester": None, "reason": None}

    def _recovery_tool(self, peer: Any, request: dict[str, Any]) -> dict[str, Any]:
        """``restart_worker`` / ``workbench_status`` (C-D70 (3)/(6)): manager only, once per tool call key."""
        parsed = HandoffService._parse(peer.role, request)
        if isinstance(parsed, dict):
            self._journal({"type": "recovery_invalid", "reason": parsed["reason"]})
            return parsed
        key, key_dict = parsed.key, parsed.key_dict()
        if parsed.role is not ActorRole.MANAGER:
            self._journal({"type": "recovery_request", "key": key_dict, "tool": parsed.tool,
                           "redacted": "tool_not_allowed_for_role"})
            return rejected("tool_not_allowed_for_role")
        with self._recovery_lock:
            if key in self._recovery_results:
                return dict(self._recovery_results[key])
            if key in self._recovery_inflight:
                return {"status": "outcome_unknown", "reason": "duplicate_in_flight"}
            self._recovery_inflight.add(key)
        started = time.monotonic()
        try:
            if parsed.tool == RESTART_WORKER_TOOL:
                result = self._restart_worker(parsed, key_dict, started)
            elif parsed.tool == STOP_SURVIVOR_TOOL:
                result = self._stop_survivor(parsed, key_dict)
            elif parsed.tool == STOP_COMMAND_TOOL:
                result = self._stop_command(parsed, key_dict)
            else:
                result = self._workbench_status(parsed, key_dict)
        except Exception as exc:  # a restart may have started: its outcome is not known here
            result = {"status": "outcome_unknown", "reason": f"backend_error:{type(exc).__name__}"}
        with self._recovery_lock:
            self._recovery_inflight.discard(key)
            if not (parsed.tool == STOP_COMMAND_TOOL and result.get("status") == "stopping"):
                self._recovery_results[key] = result  # an interim "stopping" is asked again, not replayed
            while len(self._recovery_results) > 256:
                del self._recovery_results[next(iter(self._recovery_results))]
        if parsed.tool in (RESTART_WORKER_TOOL, STOP_SURVIVOR_TOOL):
            self._journal({"type": f"{parsed.tool}_result", "key": key_dict,
                           "result": {k: v for k, v in result.items() if k != "detail"}})
        return dict(result)

    def _journal(self, record: dict[str, Any]) -> None:
        try:
            if self.handoffs is not None:
                self.handoffs.record(record)
        except (OSError, TypeError, ValueError):
            pass

    def _restart_worker(self, parsed: Any, key_dict: dict[str, Any], started: float) -> dict[str, Any]:
        args = parsed.args
        errors = validate_restart_arguments(args)
        if errors:
            self._journal({"type": "restart_worker_request", "key": key_dict, "redacted": "invalid_arguments",
                           "errors": errors})
            return rejected("invalid_arguments", errors=errors)
        reason = args["reason"].strip()
        try:
            findings = environment_value_findings({"reason": reason}, self._sensitive_values())
        except Exception:
            findings = ["reason:environment_check_unavailable"]
        if findings:
            self._journal({"type": "restart_worker_request", "key": key_dict, "redacted": "environment_value",
                           "fields": findings})
            return rejected("environment_value", fields=findings,
                            detail="Never put environment variable values in the reason.")
        self._journal({"type": "restart_worker_request", "key": key_dict, "reason": reason})
        if self._shutting_down():
            return {"status": "refused", "reason": "backend_shutdown",
                    "detail": "The backend is shutting down; the worker is not restarted."}
        if not isinstance(self.panes.get(PaneId.WORKER_OMP), OmpPane) or PaneId.WORKER_OMP not in self._launch:
            return {"status": "refused", "reason": "pane_unavailable", "detail": "There is no worker OMP pane."}
        if not self._restart_lock.acquire(blocking=False):
            return {"status": "refused", "reason": "restart_in_progress",
                    "detail": "Another OMP restart is in progress; wait for it (do not retry in a loop)."}
        with self._isolation_lock:
            rechecking = "worker" in self._isolation_rechecking
        if rechecking:
            self._restart_lock.release()
            return {"status": "refused", "reason": "restart_in_progress",
                    "detail": "The worker was just restarted and its isolation re-check still runs; wait for it."}
        job = _RestartJob(reason, "manager", time.time())
        with self._jobs_lock:  # the same lock as _abort_restart_jobs: no job is queued after the shutdown abort
            closing = self._jobs_closed or self._shutting_down()
            if not closing:
                self._restart_jobs.append(job)  # the backend loop owns the lock from here and releases it
        if closing:
            self._restart_lock.release()
            return {"status": "refused", "reason": "backend_shutdown",
                    "detail": "The backend is shutting down; the worker is not restarted."}
        if not job.done.wait(max(0.0, started + RESTART_JOB_BUDGET - time.monotonic())):
            if self._shutting_down():  # review P3-4: never "restarting" while the backend stops
                return {"status": "refused", "reason": "backend_shutdown",
                        "detail": "The backend is shutting down; no new worker session is started."}
            return {"status": "restarting", "reason": reason,
                    "detail": restart_detail(self._worker_task_open(), ready=False)}
        result = dict(job.result or {"status": "outcome_unknown", "reason": "no_result"})
        if result.get("status") != "restarted":
            return result
        pid = (result.get("process") or {}).get("pid")
        peer = None
        while time.monotonic() < started + RESTART_TOOL_BUDGET:
            peer = self._bridge_peer(ActorRole.WORKER)
            if peer is not None and peer.pid == pid:
                break
            peer = None
            time.sleep(0.05)
        flow_task = self.flow.task_view() if self.flow is not None else None
        task = None if flow_task is None else {name: flow_task.get(name) for name in (
            "task_id", "kind", "status", "active", "held_reason", "closed_reason", "summary")}
        terminal = self.terminal.watch_state() if self.terminal is not None else None
        return {"status": "restarted", "reason": reason,
                "worker": {"pane_generation": result.get("generation"), "pid": pid, "registered": peer is not None,
                           "session_id": None if peer is None else peer.session_id,
                           "generation": None if peer is None else peer.generation},
                "previous": result.get("previous"), "survivors": result.get("survivors"), "task": task,
                "terminal": terminal, "detail": restart_detail(self._worker_task_open(), ready=peer is not None)}

    def _task_status(self, task_id: str) -> str | None:
        """The status of a Task (``closed`` for a cancelled one) for the stop audit record."""
        return self.flow.task_status(task_id) if self.flow is not None else None

    def _journaled_unfinished_command(self, command_id: str) -> bool:
        """The terminal journal held a start of ``command_id`` and no end of it when it was first asked. The stop service
        asks only for ids it never registered itself, so this is a command a previous backend started and may have
        left running.

        The journal is read once, on the first such question, into an immutable index of the started-not-ended ids;
        later questions (a Worker or Manager may send any number of unknown ids) are answered from it and never touch
        the journal. A command started after the index was built is never in it. A command of this backend that is in
        it (running when it was built, or its end record lost) is never asked: the stop service answers every id it
        registered itself (``CommandStopService._registered``).

        A failed journal read is remembered (C-T2): until ``PREVIOUS_INDEX_RETRY`` has passed every question is
        answered as "not a previous backend's" without touching the journal (the caller treats the raised error that
        way too), and the first question after that reads it again."""
        with self._previous_commands_lock:
            if self._previous_commands is None:
                if self._previous_index_clock() < self._previous_index_retry_at:
                    raise OSError("the previous-backend command index could not be read; retrying later") \
                        from self._previous_index_error
                started: set[str] = set()
                try:
                    for record in self.handoffs.read_records(("terminal_started", "terminal_ended")):
                        if record["type"] == "terminal_started":
                            started.add(record.get("command_id"))
                        else:
                            started.discard(record.get("command_id"))
                except Exception as exc:
                    self._previous_index_error = exc  # chained into the errors raised inside the retry window
                    self._previous_index_retry_at = self._previous_index_clock() + PREVIOUS_INDEX_RETRY
                    raise
                self._previous_commands = frozenset(started)
                self._previous_index_error = None
            return command_id in self._previous_commands

    def _omp_pane_pids(self) -> frozenset[int]:
        """The pids of the OMP panes: the explicit ``forbidden`` set every stop target carries (a stop never
        signals the Manager's or the Worker's OMP, whatever a scan of the command's session says)."""
        return frozenset(pane.pid for pane in list(self.panes.values()) if isinstance(pane, OmpPane) and pane.pid > 0)

    def _stop_command(self, parsed: Any, key_dict: dict[str, Any]) -> dict[str, Any]:
        """CS-05: the manager stops one command Workbench tracks (a Worker ``terminal`` command, later an experiment
        run), without a user approval (CS-D06). The stop service decides the owner rule and runs the SIGINT ->
        SIGTERM -> SIGKILL episode; the result is its final state. Survivors of a previous backend are not reachable
        from here (``stop_survivor``)."""
        args = parsed.args
        errors = validate_stop_command_arguments(args)
        if errors:
            self._journal({"type": "stop_command_request", "key": key_dict, "redacted": "invalid_arguments",
                           "errors": errors})
            return rejected("invalid_arguments", errors=errors)
        reason, command_id = args["reason"].strip(), args["command_id"]
        try:
            findings = environment_value_findings({"reason": reason}, self._sensitive_values())
        except Exception:
            findings = ["reason:environment_check_unavailable"]
        if findings:
            self._journal({"type": "stop_command_request", "key": key_dict, "redacted": "environment_value",
                           "fields": findings})
            return rejected("environment_value", fields=findings,
                            detail="Never put environment variable values in the reason.")
        self._journal({"type": "stop_command_request", "key": key_dict, "command_id": command_id, "reason": reason})
        if self.command_stop is None:
            return rejected("stop_unavailable")
        return self.command_stop.stop("manager", command_id, reason=reason)

    def _stop_survivor(self, parsed: Any, key_dict: dict[str, Any]) -> dict[str, Any]:
        """C-D71 (1): the manager ends one proven process the previous backend left running (or leaves it)."""
        args = parsed.args
        errors = validate_stop_survivor_arguments(args)
        if errors:
            self._journal({"type": "stop_survivor_request", "key": key_dict, "redacted": "invalid_arguments",
                           "errors": errors})
            return rejected("invalid_arguments", errors=errors)
        reason, survivor_id = args["reason"].strip(), args["survivor_id"].strip()
        try:
            findings = environment_value_findings({"reason": reason}, self._sensitive_values())
        except Exception:
            findings = ["reason:environment_check_unavailable"]
        if findings:
            self._journal({"type": "stop_survivor_request", "key": key_dict, "redacted": "environment_value",
                           "fields": findings})
            return rejected("environment_value", fields=findings,
                            detail="Never put environment variable values in the reason.")
        self._journal({"type": "stop_survivor_request", "key": key_dict, "survivor_id": survivor_id,
                       "reason": reason})
        if self._shutting_down():
            return {"status": "refused", "reason": "backend_shutdown",
                    "detail": "The backend is shutting down; nothing was signalled."}
        result = self.survivors.stop(survivor_id, reason=reason, requester="manager")
        survivor = result.get("survivor") or {}
        entry = {"at": time.time(), "survivor_id": survivor_id, "name": survivor.get("name"),
                 "pid": survivor.get("pid"), "reason": reason, "requester": "manager",
                 "outcome": result.get("status"), "why": result.get("reason"),
                 "remaining": list(result.get("remaining") or [])}
        if result.get("status") != "refused" or survivor:
            self.survivor_stops = (self.survivor_stops + [entry])[-SURVIVOR_STOPS_KEPT:]
        _log(f"stop_survivor {survivor_id} ({survivor.get('name')} pid {survivor.get('pid')}) requested by the "
             f"manager: {result.get('status')} ({result.get('reason')})")
        self._write_record()
        return dict(result)

    def _worker_task_open(self) -> bool:
        """A Task the worker_restarted notice is sent for (the watchdog's rule: busy, or blocked and open)."""
        flow = self.flow
        if flow is None:
            return False
        if flow.watch_view() is not None:
            return True
        view = flow.task_view()
        return isinstance(view, dict) and view.get("status") == "blocked"

    def _run_restart_jobs(self) -> None:
        """The backend loop's part of restart_worker: ask the worker OMP to end, wait ``RESTART_GRACE`` without
        blocking the loop, then close it (KILL of its own session members) and respawn it (C-D62 path)."""
        while True:
            with self._jobs_lock:
                if not self._restart_jobs:
                    return
                job = self._restart_jobs[0]
            if not self._advance_restart(job):
                return
            with self._jobs_lock:
                self._restart_jobs.remove(job)

    def _advance_restart(self, job: _RestartJob) -> bool:
        """One step of a job; True once it finished (result set, restart lock released)."""
        pane, launch = self.panes.get(PaneId.WORKER_OMP), self._launch.get(PaneId.WORKER_OMP)
        try:
            if self._shutting_down():
                raise Held(Reason.BACKEND_SHUTDOWN, "the backend is shutting down; the worker was not restarted")
            if not isinstance(pane, OmpPane) or launch is None:
                raise Held(Reason.PANE_UNAVAILABLE, "worker_omp has no OMP pane in this backend")
            if job.phase == "new":
                job.phase, job.deadline = "terminating", time.monotonic() + RESTART_GRACE
                job.terminated = pane.poll() is None and pane.terminate()
                _log(f"restart_worker requested by the manager: worker OMP pid {pane.pid} "
                     f"{'asked to end' if job.terminated else 'not signalled (already exited or not provable)'}")
            if pane.poll() is None and job.terminated and time.monotonic() < job.deadline:
                return False  # still ending politely; the loop goes on meanwhile
            result = self._respawn(PaneId.WORKER_OMP, pane, launch, close_grace=0.0, cause={
                "cause": "restart_worker", "requester": "manager", "reason": job.reason, "requested_at": job.at})
            job.result = {"status": "restarted", **result, "previous": (self.panes[PaneId.WORKER_OMP].restart or {})
                          .get("previous")}
        except Held as exc:
            job.result = {"status": "failed" if exc.reason is Reason.RESTART_FAILED else "refused",
                          "reason": exc.reason.value, "detail": exc.detail}
        except Exception as exc:  # never into the backend loop
            job.result = {"status": "failed", "reason": Reason.RESTART_FAILED.value,
                          "detail": f"{type(exc).__name__}: {exc}"[:300]}
        self._restart_lock.release()
        job.done.set()
        return True

    def _abort_restart_jobs(self, detail: str) -> None:
        with self._jobs_lock:
            self._jobs_closed = True  # restart_worker queues nothing from now on
            jobs, self._restart_jobs = list(self._restart_jobs), []
        for job in jobs:
            job.result = {"status": "refused", "reason": Reason.BACKEND_SHUTDOWN.value, "detail": detail}
            self._restart_lock.release()
            job.done.set()

    def _workbench_status(self, parsed: Any, key_dict: dict[str, Any]) -> dict[str, Any]:
        """C-D70 (6): read-only; never waits on a mailbox (one bridge probe of at most 1 s)."""
        task_id, errors = validate_status_arguments(parsed.args)
        if errors:
            return rejected("invalid_arguments", errors=errors)
        flow, terminal, handoffs = self.flow, self.terminal, self.handoffs
        task = flow.status_view(task_id) if flow is not None else None
        if task_id is not None and task is None:
            return rejected("unknown_task", detail="task_id: no such Task; null means the current one")
        self._journal({"type": "workbench_status", "key": key_dict, "task_id": None if task is None
                       else task.get("task_id")})
        if task is not None and terminal is not None:
            try:
                runs = terminal.runs_for_task(task["task_id"])
                task["commands_run"] = list(runs)
                task["commands_run_notes"] = list(getattr(runs, "notes", ()))
            except Exception:
                task["commands_run"], task["commands_run_notes"] = None, ["the terminal journal could not be read"]
        peer = self._bridge_peer(ActorRole.WORKER)
        probe = self._probe(ActorRole.WORKER) if peer is not None else None
        pane = self.panes.get(PaneId.WORKER_OMP)
        restarts = [{name: entry.get(name) for name in ("at", "cause", "requester", "reason", "generation")}
                    | {"pid": (entry.get("process") or {}).get("pid")}
                    for entry in self.restarts if entry.get("pane") == PaneId.WORKER_OMP.value][-RESTARTS_SHOWN:]
        worker = {**(flow.worker_view() if flow is not None else {}),
                  "omp": None if probe is None else ("idle" if probe.get("idle") is True and probe.get("pending")
                                                     is False and probe.get("inFlightToolCount") == 0 else "busy"),
                  "connected": peer is not None, "session_id": None if peer is None else peer.session_id,
                  "generation": None if peer is None else peer.generation,
                  "pane_generation": getattr(pane, "generation", None), "pid": getattr(pane, "pid", None),
                  # read only: poll() would reap the child off the backend loop
                  "alive": isinstance(pane, OmpPane) and pane.returncode is None, "restarts": restarts}
        reports = []
        for entry in (handoffs.report_entries() if handoffs is not None else []):
            dropped = entry.get("origin") == "worker" and entry.get("state") in ("rejected", "held_paused")
            if (entry.get("state") not in ("pending", "delivering", "unknown") and not dropped) \
                    or entry.get("submitted"):
                continue
            text, cut = bounded(entry.get("text"))
            state = entry["state"]
            if state == "pending" and entry.get("status") == "deferred":
                state = "deferred"
            if dropped:  # p27-cw19-fix-01: a worker message that was queued but never sent is listed, not hidden
                state = "not_sent"
            reports.append({"task_id": entry.get("task_id"), "message_id": entry.get("message_id"),
                            "kind": entry.get("report_kind"), "origin": entry.get("origin"), "state": state,
                            "reason": entry.get("reason"), "blockers": entry.get("blockers"),
                            "requeued": entry.get("requeued"), "text": text, "text_truncated": cut})
        watchdog = self.watchdog
        startup = self.startup or {}
        backend = {"startup": startup.get("classification"), "run": startup.get("run"),
                   "outbox_not_sent": startup.get("outbox_lost_count", 0),
                   "survivors": [{name: item.get(name) for name in (
                       "survivor_id", "name", "pid", "comm", "state", "stoppable", "identity", "why_not", "stop")}
                       for item in self.survivors.views()],
                   "holds": self.hold.reasons(), "boot_confirmation_required": bool(self.boot.get(
                       "confirmation_required"))}
        return {"status": "ok", "backend": backend, "task": task, "worker": worker,
                "terminal": terminal.watch_state() if terminal is not None else None,
                "reports": reports[-STATUS_REPORTS_MAX:], "reports_omitted": max(0, len(reports) - STATUS_REPORTS_MAX),
                "watchdog": None if watchdog is None else watchdog.view().get("watch")}

    def _bridge_peer(self, role: Any) -> Any:
        try:
            return self.bridge.peer(role, 0) if self.bridge is not None else None
        except (BridgeDisconnected, MailboxError):
            return None

    def _sensitive_values(self) -> tuple[str, ...]:
        """Secret-like environment values and the bridge tokens; compared in memory, never stored."""
        tokens = tuple(launch["env"].get("WORKBENCH_G3_TOKEN", "") for launch in list(self._launch.values()))
        return sensitive_environment_values(self.environment) + tuple(token for token in tokens if token)

    # -- CW-18 pause/resume (C-D66: Tasks need no UI approval) -------------------
    def pause(self) -> dict[str, Any]:
        return {"automation": dict(self.pause_hook())}

    def resume(self, reconciled: bool) -> dict[str, Any]:
        if reconciled is not True:
            raise Held(Reason.RESUME_NOT_RECONCILED, "resume needs reconciled: true")
        return {"automation": dict(self.resume_hook())}

    # -- Task Inbox (TI-09): Hub-only ui_v1 requests ----------------------------
    def inbox_notice(self, request_id: str, delivery_id: str, event: str, fields: dict[str, Any]) -> dict[str, Any]:
        """ui_v1 ``inbox_notice`` (TI-10): queue one ``inbox_request`` notice for the manager behind the waiting
        notices (the watchdog sends it only into an idle manager with an empty composer, P2-AC-10). The final
        outcome goes to the Hub as hub_v1 ``inbox_delivery`` (kept in memory until the Hub takes it). The same
        ``delivery_id`` again answers the notice already queued for it; nothing is queued twice. It runs on the
        UI loop thread and only queues."""
        from workbench.backend.flow_recovery import INBOX_NOTICE_TYPE
        from workbench.backend.inbox_link import manager_notice_content
        watchdog = getattr(self, "watchdog", None)
        if watchdog is None:
            raise Held(Reason.UNSUPPORTED_TYPE, "this backend has no notice queue")
        with self._inbox_notice_lock:
            known = self._inbox_notices
            if delivery_id in known:
                return {"queued": True, "notice_id": known[delivery_id]}
            content = manager_notice_content(event, fields)

            def on_result(outcome: str) -> None:
                link = self.inbox_link
                if link is not None:
                    link.report_delivery(request_id, delivery_id, outcome)
                _log(f"inbox notice for request {request_id}: {outcome}")
            notice_id = watchdog.enqueue_notice(ActorRole.MANAGER, INBOX_NOTICE_TYPE, content, on_result=on_result,
                                                first=False)
            known[delivery_id] = notice_id
            while len(known) > INBOX_NOTICES_KEPT:
                known.pop(next(iter(known)))
        return {"queued": True, "notice_id": notice_id}

    def _inbox_view(self) -> dict[str, Any] | None:
        """ui_v1 snapshot ``inbox`` (TI-10, additive): the request notices waiting for the manager."""
        watchdog = getattr(self, "watchdog", None)
        if watchdog is None:
            return None
        try:
            return watchdog.inbox_view()
        except Exception:
            return None

    def _previous_task_command(self, task_id: str) -> dict[str, Any] | None:
        """A previous incarnation's command is observed separately from current stop targets."""
        return survivor_task_command(self.terminal.runs_for_task(task_id), self.survivors)

    def cancel_task(self, task_id: str, request_id: str, expect: dict[str, Any], reason: str | None) -> dict[str, Any]:
        """ui_v1 ``cancel_task`` (TI-13): the user's cancel of one Task (``TaskFlow.cancel_by_user``) and, when the
        confirmed command runs, its user stop (CS-O10) on a thread of its own. Runs on the UI loop thread: it only
        takes the flow lock briefly and never waits for the stop."""
        flow = getattr(self, "flow", None)
        if flow is None:
            raise Held(Reason.UNSUPPORTED_TYPE, "this backend has no Task flow")
        answer = flow.cancel_by_user(task_id, reason, expect, request_id=request_id)
        if answer.get("status") != "accepted":
            raise Held(Reason.TASK_CHANGED, str(answer.get("detail") or "the Task changed"))
        result = {"cancel": answer["cancel"], "stop": answer["stop"]}
        if answer.get("repeat"):
            result["repeat"] = True
        stop = answer["stop"]
        _log(f"user cancel of Task {task_id} (request {request_id}): {answer['cancel']}"
             + ("" if stop is None else f", stop {stop.get('status')} {stop.get('command_id')}"))
        return result

    task_status_budget = TASK_STATUS_BUDGET

    def task_status(self, task_ids: list[str], detail: bool) -> dict[str, Any]:
        """ui_v1 ``task_status``: read only (TaskFlow views, ``tasks.sqlite3`` on one read-only connection, the
        terminal journal); no model call and no bridge frame (P2-AC-06). It runs on the UI loop thread, so the whole
        call has ``task_status_budget`` seconds: an id not read in time is ``{task_id, timeout: true}`` and the answer
        carries ``timeout: true``."""
        deadline = time.monotonic() + self.task_status_budget
        items: list[dict[str, Any]] = []
        with TaskStore(self.layout.tasks, deadline) as store:
            for task_id in task_ids:
                if time.monotonic() >= deadline:
                    items.append({"task_id": task_id, "timeout": True})
                    continue
                try:
                    items.append(self._task_status_item(task_id, detail, store))
                except TimeoutError:
                    items.append({"task_id": task_id, "timeout": True})
        answer: dict[str, Any] = {"tasks": items}
        if any(item.get("timeout") for item in items):
            answer["timeout"] = True
        return answer

    def _task_status_item(self, task_id: str, detail: bool, store: "TaskStore") -> dict[str, Any]:
        view = self.flow.status_view(task_id) if self.flow is not None else None
        if view is None:
            return {"task_id": task_id, "exists": False}
        task = self.flow.tasks.get(task_id)
        cancel = getattr(task, "cancel_requested", None) or {}
        last = view.get("last_result") or {}
        commands = []
        runs: list = []
        if self.terminal is not None:
            try:
                runs = self.terminal.runs_for_task(task_id)
            except Exception:  # the list is a view; an unreadable journal leaves it empty
                runs = []
            commands = [{"command_id": item.get("command_id"), "owner": "worker", "exit_code": item.get("exit_code"),
                         "log_path": item.get("log_path")} for item in runs]
        stored = store.read(task_id, detail=detail)
        for run in stored["runs"]:
            if last.get("run_id") == run["run_id"]:
                run["exit_code"] = run["exit_code"] if run["exit_code"] is not None else last.get("exit_code")
                run["stopped_by"] = run["stopped_by"] or last.get("stopped_by")
            if view.get("kind") == "experiment":
                run["log_sources"] = [{"source_kind": "run", "source_id": run["run_id"]}]
        item = {"task_id": task_id, "exists": True, "status": view.get("status"),
                "closed_reason": view.get("closed_reason"), "revision": view.get("revision"),
                "cancel_requested_by": "user" if getattr(task, "user_cancel", None) else (
                    cancel.get("by") if isinstance(cancel, dict) else None),
                "runs": stored["runs"], "commands": commands,
                "command": running_task_command(view, self.terminal) or survivor_task_command(
                    runs, getattr(self, "survivors", None))}
        if detail:
            item["reports"] = stored["reports"]
        return item

    def _default_pause(self) -> dict[str, Any]:
        if self.automation.get("state") != "paused":
            self.automation = {"state": "paused", "source": "user", "detail": "paused from the UI",
                               "previous": self.automation.get("state")}
        return self.automation

    def _default_resume(self) -> dict[str, Any]:
        if self.automation.get("state") == "paused":
            self.automation = {"state": "idle", "source": "user", "detail": "resumed (reconciled)"}
        return self.automation

    def _omp_idle(self, role: Any) -> bool | None:
        """True/False from the OMP's bridge state; None when it is not connected or does not answer."""
        if self.bridge is None:
            return None
        try:
            return self.bridge.probe(role, timeout=1.0).get("idle") is True
        except (MailboxError, OSError, TimeoutError):
            return None

    def _shell_exported_names(self, names: Sequence[str]) -> set[str] | None:
        """CW-16 D-B2-1 (C-D55): the names the live host shell exports now (not the start-up environment)."""
        shell = self.shell
        if shell is None or shell.exited():
            return None
        return shell.exported_names(names)

    def _host_shell_port(self) -> HostShellPort | None:
        shell = self.shell
        if shell is None or shell.exited():
            return None
        return HostShellPort(shell, lambda: self.shell)

    def _automation_port(self) -> dict[str, Any]:
        return {"portVersion": 2, "kind": "AutomationState", "payload": {
            "paused": self._automation_paused(), "cancelled": False,
            "metadataHealthy": self.hold.reason_for(None) != METADATA_HOLD and not self._metadata_failures,
            "approvalValid": True}}

    def _make_workflow(self, repository: TaskRepository) -> TaskWorkflow:
        """Runs on the task-flow runner thread: its own mailbox on the shared bridge."""
        with self._important_sink_lock():
            automation_loop = getattr(self, "automation_loop", None)
            workflow = TaskWorkflow(repository, TaskMailbox(repository, self.bridge),
                                    worker_port=G3WorkerResponsePort(self.bridge),
                                    automation_source=self._automation_port,
                                    raw_store=self.raw_logs,
                                    segmented_raw_port=getattr(self, "segmented_raw_port", None),
                                    segmented_raw_port_factory=self._new_raw_port,
                                    metadata_admission=None if automation_loop is None else automation_loop.metadata,
                                    metadata_outcome=self._metadata_event,
                                    subject_log=getattr(self, "subject_log", None),
                                    subject_capture_failure=self._mark_important_capture_unknown)
            self._important_workflows.add(workflow)
            return workflow

    def set_automation_status(self, status: dict[str, Any]) -> None:
        """CW-18 publishes AutomationState/run status here; pushed to the UI as state."""
        self.automation = dict(status)

    def require_boot_confirmation(self) -> None:
        """Hold automatic work until ``confirm_boot`` (the start-up reconcile does this for a changed boot)."""
        self.boot.update({"confirmation_required": True, "confirmed": False})
        self.hold.set(BOOT_HOLD, detail="required")

    def _queue_restart_notice(self) -> None:
        """C-D71 (2): one ``backend_restarted`` notice for the new manager session when a Task is open.

        It goes through the watchdog queue, which retries while the manager is
        not connected or ``_notice`` answers ``paused`` (paused, before
        confirm-boot, metadata or model hold) and never sends it twice.
        """
        startup = self.startup or {}
        classification = startup.get("classification")
        if classification in (None, FRESH) or self.flow is None or self.watchdog is None:
            return
        fields = self._restart_notice_fields(None)
        if fields is None:
            return
        task_id = fields["task_id"]
        enqueue = self.watchdog.enqueue_notice
        if accepts_keyword(enqueue, "build"):  # VM F1: the content is made again when it is sent
            notice_id = enqueue(ActorRole.MANAGER, "backend_restarted", fields,
                                build=lambda: self._restart_notice_fields(task_id))
        else:
            notice_id = enqueue(ActorRole.MANAGER, "backend_restarted", fields)
        self._restart_notice = {"notice_id": notice_id, "task_id": task_id, "state": "queued"}
        _log(f"backend_restarted notice queued for the manager (Task {task_id})")

    def _restart_notice_fields(self, task_id: str | None) -> dict[str, Any] | None:
        """The ``backend_restarted`` fields from the current state (VM F1: built when it is sent); None when the
        Task it is about is closed or another Task is open now (the notice no longer applies)."""
        startup = self.startup or {}
        task = self.flow.task_view() if self.flow is not None else None
        if not isinstance(task, dict) or task.get("status") == "closed" \
                or (task_id is not None and task.get("task_id") != task_id):
            if task_id is not None and isinstance(self._restart_notice, dict):
                self._restart_notice["state"] = "dropped_task_closed"
                _log(f"backend_restarted notice dropped: Task {task_id} is no longer open")
            return None
        survivors = [{name: item.get(name) for name in ("survivor_id", "name", "pid", "comm", "stoppable",
                                                         "identity", "why_not")}
                     for item in self.survivors.views() if item.get("state") == "alive"]
        return {"task_id": task.get("task_id"),
                "task": {name: task.get(name) for name in ("task_id", "kind", "status", "summary", "held_reason",
                                                           "run_id")},
                "classification": startup.get("classification"), "run": startup.get("run"), "survivors": survivors,
                "outbox_not_sent": startup.get("outbox_lost_count", 0), "instruction": BACKEND_RESTARTED_HINT}


_RUN_ENDS = ("completed", "failed", "cancelled")


def _decoded_json(text: object) -> Any:
    try:
        return json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return None


class TaskStore:
    """Read-only view of ``tasks.sqlite3`` for ``task_status``: one connection (``mode=ro``, the path quoted by
    ``Path.as_uri``) for the whole call, never writing; a statement still running at ``deadline`` (monotonic) is
    interrupted and :meth:`read` raises ``TimeoutError``. An unopenable or unreadable store reads as empty."""

    def __init__(self, path: Path, deadline: float):
        self.deadline = deadline
        self.connection: sqlite3.Connection | None = None
        try:
            uri = Path(os.path.abspath(path)).as_uri() + "?mode=ro"
            self.connection = sqlite3.connect(uri, uri=True,
                                              timeout=max(0.05, min(1.0, deadline - time.monotonic())))
            self.connection.set_progress_handler(lambda: 1 if time.monotonic() >= self.deadline else 0, 1000)
        except sqlite3.Error:
            self.close()

    def __enter__(self) -> "TaskStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def read(self, task_id: str, *, detail: bool) -> dict[str, list]:
        if self.connection is None:
            return {"runs": [], "reports": []}
        try:
            return _read_task_rows(self.connection, task_id, detail)
        except sqlite3.OperationalError as exc:
            if time.monotonic() >= self.deadline:
                raise TimeoutError("task store read passed the task_status deadline") from exc
        except sqlite3.Error:
            pass
        return {"runs": [], "reports": []}


def read_task_store(path: Path, task_id: str, *, detail: bool, budget: float = TASK_STATUS_BUDGET) -> dict[str, list]:
    """One Task's runs (and with ``detail`` its worker reports to the manager) through its own :class:`TaskStore`."""
    with TaskStore(path, time.monotonic() + budget) as store:
        return store.read(task_id, detail=detail)


def _read_task_rows(connection: sqlite3.Connection, task_id: str, detail: bool) -> dict[str, list]:
    runs: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    rows = connection.execute("SELECT run_id, created_at FROM runs WHERE task_id = ? ORDER BY created_at, rowid",
                              (task_id,)).fetchall()
    for run_id, created_at in rows:
        events = connection.execute("SELECT kind, details_json, created_at FROM run_events WHERE run_id = ? "
                                    "ORDER BY rowid", (run_id,)).fetchall()
        started = next((at for kind, _, at in events if kind == "started"), None)
        end = next(((kind, _decoded_json(text) or {}, at) for kind, text, at in reversed(events)
                    if kind in _RUN_ENDS), None)
        details = end[1] if end is not None and isinstance(end[1], dict) else {}
        runs.append({"run_id": run_id, "status": end[0] if end is not None else ("running" if started else
                                                                                 "created"),
                     "exit_code": details.get("exit_code"), "started_at": started or created_at,
                     "ended_at": end[2] if end is not None else None, "stopped_by": details.get("stopped_by"),
                     "log_sources": []})
    if detail:
        for message_id, content, created_at in connection.execute(
                "SELECT message_id, content_json, created_at FROM messages WHERE task_id = ? ORDER BY rowid",
                (task_id,)).fetchall():
            content = _decoded_json(content)
            if not isinstance(content, dict) or (content.get("sender_role"), content.get("target_role")) != (
                    "worker", "manager"):
                continue
            payload = _decoded_json(content.get("payload"))
            payload = payload if isinstance(payload, dict) else {}
            text = payload.get("message")
            text = text if isinstance(text, str) else json.dumps(payload, ensure_ascii=False)
            encoded = text.encode("utf-8")[:ui_v1.MAX_REPORT_TEXT_BYTES]
            reports.append({"message_id": message_id, "kind": payload.get("kind") or content.get("kind"),
                            "at": created_at, "text": encoded.decode("utf-8", "ignore")})
    return {"runs": runs, "reports": reports}


def running_task_command(view: Mapping[str, Any], terminal: Any) -> dict[str, Any] | None:
    """TI-13: a Task view's Workbench command that has not ended (its ``host_commands``) as ``{command_id, owner,
    label, state}``, else None; what the Hub shows and binds a cancel confirmation to (``task_status.command``)."""
    for item in view.get("host_commands") or ():
        if not isinstance(item, Mapping) or not isinstance(item.get("command_id"), str):
            continue
        command_id = item["command_id"]
        if item.get("kind") == "experiment":
            label = f"experiment {command_id[:8]}"
        else:
            try:
                running = terminal.running_host_command() if terminal is not None else None
            except Exception:  # a view: an unreadable label stays unknown
                running = None
            label = running.get("label") if isinstance(running, Mapping) and \
                running.get("command_id") == command_id else None
        return {"command_id": command_id, "owner": item.get("owner"), "label": label,
                "state": item.get("state") or "running"}
    return None


def survivor_task_command(runs: Sequence[Mapping[str, Any]], survivors: Any) -> dict[str, Any] | None:
    """TI-13 (verification defect A): a Task command a previous backend left without an end (the journal rebuilds it
    as ``unknown``) while a process of that backend is still alive (``SurvivorRegistry.alive``, read from ``/proc``)
    may still run: ``{command_id, owner, label, state: "survivor"}``, so the Hub never closes a cancelled request
    over it. Nothing is signalled (C-D71 (1)); a survivor is stopped only by ``stop_survivor``."""
    pending = [item for item in runs or () if isinstance(item, Mapping) and item.get("status") == "unknown"
               and isinstance(item.get("command_id"), str)]
    if not pending or survivors is None:
        return None
    try:
        alive = survivors.alive()
    except Exception:  # unreadable: it may still run
        alive = [None]
    if not alive:
        return None
    last = pending[-1]
    return {"command_id": last["command_id"], "owner": "worker", "label": last.get("command"), "state": "survivor"}


def experiment_host_command(task: dict[str, Any] | None) -> dict[str, Any] | None:
    """The running experiment command (owner ``manager``) of a Task view as the UI's ``host_shell.command``, else None.

    Read from ``host_commands`` (CS-08/09) so the flow needs no second accessor; the host terminal holds at most one.
    """
    commands = task.get("host_commands") if isinstance(task, dict) else None
    for item in commands if isinstance(commands, list) else ():
        if isinstance(item, dict) and item.get("kind") == "experiment" and isinstance(item.get("command_id"), str):
            return {"command_id": item["command_id"], "owner": "manager",
                    "label": f"experiment {item['command_id'][:8]}", "state": item.get("state") or "running"}
    return None


def _with_home_problems(result: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Add auth-link problems (C-D64) seen around one check as warnings; a leak or failure keeps its state."""
    if not problems:
        return result
    result = dict(result)
    result["warnings"] = list(result.get("warnings") or []) + problems
    if result.get("state") == "ok":
        result["state"] = "warning"
    return result


def run_backend(layout: DataLayout, plan: LaunchPlan, project_dir: str) -> int:
    backend = Backend(layout, plan, project_dir=project_dir, environment=dict(os.environ))
    return backend.run()


def main_backend(args: Any) -> int:
    layout = DataLayout(Path(args.data_dir), runtime_root=Path(args.runtime_root) if getattr(args, "runtime_root", None) else None)
    plan = LaunchPlan(ShellChoice(args.shell_kind, args.shell_path), args.omp, args.omp_version,
                      args.bridge_extension, tuple(args.omp_arg or ()), getattr(args, "pi", None),
                      getattr(args, "pi_version", None), getattr(args, "worker_model", None),
                      getattr(args, "manager_engine", "omp"), getattr(args, "manager_model", None),
                      getattr(args, "manager_profile", None), getattr(args, "worker_profile", None))
    try:
        return run_backend(layout, plan, args.project_dir)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1
