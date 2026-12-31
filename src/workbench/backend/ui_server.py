"""Non-blocking UDS server for the ui_v1 contract.

The server owns only connections. Pane, shell, bridge and shutdown decisions
belong to the controller. Closing, detaching or misbehaving clients never stop
the backend: a protocol error closes only that connection, and a request whose
handler fails unexpectedly is answered with ``internal_error``.
"""

from __future__ import annotations

from collections import deque
import errno
import os
from pathlib import Path
import queue
import select
import socket
import stat
import struct
import sys
import threading
import time
import traceback
from typing import Any, Callable, Iterable, Protocol

from workbench.contracts import ui_v1
from workbench.contracts.ui_v1 import ClientType, Reason, ServerType
from workbench.contracts.v1 import ContractError, DisplayChunk, PaneId

MAX_OUTBOUND_BYTES = 16 * 1024 * 1024
RECV_BYTES = 256 * 1024
MAX_CONNECTIONS = 16
MAX_STOPS_IN_FLIGHT = 8  # stop_command requests answered but not yet finished (each waits on its own thread)
# The only attach-requiring requests a non-attached ``NON_ATTACHED_CONTROL_CLIENTS`` connection may send (HB-06)
_UNATTACHED_CONTROL = frozenset({ClientType.PAUSE, ClientType.RESUME})
# Task Inbox (TI-09): requests served to the Hub only (same name + peer uid rule, attached or not); never to a UI
_HUB_ONLY = frozenset({ClientType.INBOX_NOTICE, ClientType.TASK_STATUS, ClientType.CANCEL_TASK})
# ... of which these change backend state, so the peer must also be the verified running Hub process (``hub_peer``)
_HUB_PROCESS_ONLY = frozenset({ClientType.INBOX_NOTICE, ClientType.CANCEL_TASK})
# WBX-E1: shared attachments (the Hub's ``share_attach``) next to the single primary attach. Hub restarts can overlap
# an old connection that has not closed yet, hence more than one.
MAX_SHARED_ATTACHMENTS = 4
# ... which may not move the backend focus (it moves the UI's) or detach the primary: these stay primary-only
_PRIMARY_ONLY = frozenset({ClientType.FOCUS, ClientType.DETACH, ClientType.TAKEOVER_CURRENT,
                           ClientType.SET_HOST_EXECUTOR, ClientType.DECIDE_HOST_COMMANDS, ClientType.SHELL_TAB})


class Held(Exception):
    """A controller refusal carrying a contract reason for the client."""

    def __init__(self, reason: Reason, detail: str):
        super().__init__(detail)
        self.reason, self.detail = reason, detail


class Controller(Protocol):
    def snapshot(self) -> dict[str, Any]: ...
    def replay(self) -> list[DisplayChunk]: ...
    def on_attach(self, size: tuple[int, int] | None) -> None: ...
    def on_detach(self) -> None: ...
    def admit(self, pane: PaneId, data: bytes, kind: str) -> tuple[Reason, str] | None: ...
    def resize(self, pane: PaneId | None, rows: int, cols: int) -> None: ...
    def set_focus(self, pane: PaneId) -> None: ...
    def decide_host_commands(self, approval_id: str, approve: bool) -> dict[str, Any]: ...
    def set_host_executor(self, executor: str, epoch: str) -> dict[str, Any]: ...
    def takeover_request(self) -> dict[str, Any]: ...
    def takeover_confirm(self) -> dict[str, Any]: ...
    def takeover_current(self, target: dict[str, Any]) -> dict[str, Any]: ...
    def handoff(self) -> dict[str, Any]: ...
    def shutdown_request(self) -> dict[str, Any]: ...
    def shutdown_confirm(self, token: str) -> dict[str, Any]: ...
    def confirm_boot(self, boot_id: str) -> dict[str, Any]: ...
    def important_archive_close(self, kind: str, identity: str) -> dict[str, Any]: ...
    def important_delete_db(self, identity: str) -> dict[str, Any]: ...
    def raw_query(self, kind: str, identity: str, offset: int, limit: int) -> dict[str, Any]: ...
    def raw_status(self) -> dict[str, Any]: ...
    def restart_pane(self, pane: PaneId) -> dict[str, Any]: ...
    def kill_pane(self, pane: PaneId) -> dict[str, Any]: ...
    def stop_command(self, command_id: str) -> dict[str, Any]: ...
    def pause(self) -> dict[str, Any]: ...
    def resume(self, reconciled: bool) -> dict[str, Any]: ...
    # Task Inbox (TI-09), Hub only: raise ``Held`` for a refusal (``unsupported_type`` until implemented)
    def inbox_notice(self, request_id: str, delivery_id: str, event: str, fields: dict[str, Any]) -> dict[str, Any]: ...
    def task_status(self, task_ids: list[str], detail: bool) -> dict[str, Any]: ...
    def cancel_task(self, task_id: str, request_id: str, expect: dict[str, Any],
                    reason: str | None) -> dict[str, Any]: ...


class _Connection:
    def __init__(self, sock: socket.socket, peer: tuple[int, int] | None = None):
        self.sock = sock
        # (pid, uid) of the connecting process, read by the server at accept (SO_PEERCRED); None when unreadable
        self.peer = peer
        self.decoder = ui_v1.FrameDecoder()
        self.version: int | None = None
        self.client = ""
        self.outbound = bytearray()
        # Frame boundaries of ``outbound``: lengths of the queued frames (head first) and how many bytes of
        # the head frame are already written. Updated per send/write, amortised O(1) per frame.
        self.frame_lengths: deque[int] = deque()
        self.head_sent = 0
        self.closing = False

    def fileno(self) -> int:
        return self.sock.fileno()


class UiServer:
    def __init__(self, path: Path, controller: Controller, *, max_outbound: int = MAX_OUTBOUND_BYTES,
                 hub_peer: Callable[[int], bool] | None = None):
        """``hub_peer(pid)``: whether ``pid`` is the verified running Hub; ``inbox_notice``/``cancel_task`` (which
        change backend state) need it on top of the name + uid rule. The backend always passes it
        (``inbox_link.HubPeerCheck``); None (a test of the name + uid gate alone) skips that extra check."""
        self.path = Path(path)
        self.controller = controller
        self.hub_peer = hub_peer
        self.max_outbound = max_outbound
        self.connections: list[_Connection] = []
        self.attached: _Connection | None = None
        # WBX-E1: the Hub's shared attachments, in attach order; they get display and state like the primary
        self.shared: list[_Connection] = []
        self.stats = {"accepted": 0, "closed": 0, "protocol_errors": 0, "version_rejects": 0,
                      "attaches": 0, "detaches": 0, "handler_errors": 0}
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)
        try:
            listener.bind(str(self.path))
        except BaseException:
            listener.close()
            raise
        finally:
            os.umask(previous)
        os.chmod(self.path, 0o600)
        created = self.path.lstat()
        self._identity = (created.st_dev, created.st_ino)
        listener.listen(8)
        listener.setblocking(False)
        self.listener: socket.socket | None = listener
        # stop_command (CS-O10): the controller waits up to ~25 s, so each request runs on its own thread; the
        # thread only queues its outcome here and the loop thread (the only one that touches a socket) delivers it
        self._stop_finals: queue.SimpleQueue[tuple[_Connection, str, str, dict[str, Any]]] = queue.SimpleQueue()
        self._stops_in_flight = 0  # loop thread only

    # -- event loop ------------------------------------------------------
    def poll(self, timeout: float, *, extra_read: Iterable[int] = (),
             extra_write: Iterable[int] = ()) -> set[int]:
        self._deliver_stop_finals()
        reads: list[Any] = [*extra_read]
        writes: list[Any] = [*extra_write]
        if self.listener is not None:
            reads.append(self.listener)
        for connection in self.connections:
            if not connection.closing:
                reads.append(connection)
            if connection.outbound:
                writes.append(connection)
        try:
            readable, writable, _ = select.select(reads, writes, [], max(0.0, timeout))
        except InterruptedError:
            return set()
        ready: set[int] = set()
        for item in readable:
            if item is self.listener:
                self._accept()
            elif isinstance(item, _Connection):
                self._read(item)
            else:
                ready.add(item)
        for item in writable:
            if isinstance(item, _Connection):
                self._write(item)
            else:
                ready.add(item)
        self._deliver_stop_finals()
        self._reap()
        return ready

    def _accept(self) -> None:
        assert self.listener is not None
        while True:
            try:
                sock, _ = self.listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                if exc.errno in {errno.EMFILE, errno.ENFILE}:
                    return
                raise
            sock.setblocking(False)
            try:
                peer = self.peer_identity(sock)
            except OSError:
                peer = None
            connection = _Connection(sock, peer)
            self.stats["accepted"] += 1
            if len(self.connections) >= MAX_CONNECTIONS:
                self._fail(connection, Reason.PROTOCOL_ERROR, "too many connections")
            self.connections.append(connection)

    def peer_identity(self, sock: socket.socket) -> tuple[int, int]:
        """``(pid, uid)`` of the process at the other end of an accepted connection, from the kernel (SO_PEERCRED).

        Read once at accept. Tests override it in a subclass to inject another peer (HB-06, seam S5)."""
        pid, uid, _gid = struct.unpack("iII", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                               struct.calcsize("iII")))
        return pid, uid

    def _read(self, connection: _Connection) -> None:
        try:
            data = connection.sock.recv(RECV_BYTES)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            self._drop(connection)
            return
        try:
            frames = connection.decoder.feed(data)
        except ui_v1.ProtocolError as exc:
            self.stats["protocol_errors"] += 1
            self._fail(connection, Reason.PROTOCOL_ERROR, str(exc))
            return
        for frame in frames:
            if connection.closing:
                return
            self._handle(connection, frame)

    def _write(self, connection: _Connection) -> None:
        try:
            sent = connection.sock.send(connection.outbound)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            self._drop(connection)
            return
        del connection.outbound[:sent]
        done = connection.head_sent + sent
        lengths = connection.frame_lengths
        while lengths and done >= lengths[0]:
            done -= lengths.popleft()
        connection.head_sent = done

    def _reap(self) -> None:
        for connection in list(self.connections):
            if connection.closing and not connection.outbound:
                self._drop(connection)

    # -- sending ---------------------------------------------------------
    def _send(self, connection: _Connection, data: bytes) -> None:
        """Queue one whole encoded frame. Nothing is queued once the connection is closing."""
        if connection.closing:
            return
        if len(connection.outbound) + len(data) > self.max_outbound:
            # A client that does not read cannot hold backend memory; it may reattach. Keep the unsent
            # rest of a partially written frame so the stream stays decodable, drop only whole unsent
            # frames, and end with CLOSING slow_client.
            lengths = connection.frame_lengths
            if connection.head_sent:
                del connection.outbound[lengths[0] - connection.head_sent:]
                connection.frame_lengths = deque([lengths[0]])
            else:
                connection.outbound.clear()
                lengths.clear()
            self._queue(connection, ui_v1.encode_frame(
                {"v": ui_v1.VERSION, "type": ServerType.CLOSING.value, "reason": Reason.SLOW_CLIENT.value}))
            connection.closing = True
            self._release(connection)
            return
        self._queue(connection, data)

    @staticmethod
    def _queue(connection: _Connection, frame: bytes) -> None:
        connection.outbound.extend(frame)
        connection.frame_lengths.append(len(frame))

    def _header(self, connection: _Connection, header: dict[str, Any], payload: bytes = b"") -> None:
        self._send(connection, ui_v1.encode_frame(header, payload))

    def _fail(self, connection: _Connection, reason: Reason, detail: str) -> None:
        self._header(connection, ui_v1.reject(reason, detail))
        connection.closing = True
        self._release(connection)

    def _drop(self, connection: _Connection) -> None:
        self._release(connection)
        if connection in self.connections:
            self.connections.remove(connection)
            self.stats["closed"] += 1
        try:
            connection.sock.close()
        except OSError:
            pass

    def _release(self, connection: _Connection) -> None:
        """A closing or closed connection leaves its attachment: the primary detaches, a shared one leaves the set
        (WBX-E1; the primary and the other attachments are not touched)."""
        if connection is self.attached:
            self._detach(connection)
        if connection in self.shared:
            self.shared.remove(connection)

    def _detach(self, connection: _Connection) -> None:
        if self.attached is connection:
            self.attached = None
            self.stats["detaches"] += 1
            self.controller.on_detach()

    def _attachments(self) -> list[_Connection]:
        """The primary attach and every shared attachment that is not closing (a copy: sending may drop one)."""
        primary = [self.attached] if self.attached is not None else []
        return [c for c in primary + self.shared if not c.closing]

    def broadcast(self, chunk: DisplayChunk) -> None:
        attachments = self._attachments()
        if attachments:
            frame = ui_v1.encode_display(chunk)
            for connection in attachments:
                self._send(connection, frame)

    def primary_display(self, chunk: DisplayChunk) -> None:
        if self.attached is not None and not self.attached.closing:
            self._send(self.attached, ui_v1.encode_display(chunk))

    @staticmethod
    def _public(snapshot):
        return {k: v for k, v in snapshot.items() if k != "shell_tabs"}

    def push_state(self, snapshot: dict[str, Any]) -> None:
        for connection in self._attachments():
            view = snapshot if connection is self.attached else self._public(snapshot)
            self._header(connection, {"v": ui_v1.VERSION, "type": ServerType.STATE.value, "snapshot": view})

    # -- requests --------------------------------------------------------
    def _handle(self, connection: _Connection, frame: ui_v1.Frame) -> None:
        header = frame.header
        if connection.version is None:
            if header.get("type") != ClientType.HELLO.value:
                self._fail(connection, Reason.HELLO_REQUIRED, "first frame must be hello")
                return
            try:
                message = ui_v1.parse_client_frame(frame, None)
            except ContractError as exc:
                self._fail(connection, Reason.PROTOCOL_ERROR, str(exc))
                return
            version = ui_v1.negotiate(message.fields["versions"])
            if version is None:
                self.stats["version_rejects"] += 1
                self._fail(connection, Reason.VERSION_MISMATCH,
                           f"client versions {message.fields['versions']!r} not supported")
                return
            connection.version, connection.client = version, message.fields["client"]
            self._header(connection, {"v": version, "type": ServerType.WELCOME.value,
                                      "contract": ui_v1.CONTRACT_NAME, "version": version,
                                      "backend_pid": os.getpid()})
            return
        if not ui_v1.version_matches(header, connection.version):
            self.stats["version_rejects"] += 1
            self._fail(connection, Reason.VERSION_MISMATCH,
                       f"frame version {header.get('v')!r} != negotiated {connection.version}")
            return
        raw_id = header.get("id") if isinstance(header.get("id"), str) else None
        try:
            ClientType(header.get("type"))
        except ValueError:
            self._header(connection, ui_v1.result(raw_id, False, reason=Reason.UNSUPPORTED_TYPE,
                                                  detail=f"unsupported type {header.get('type')!r}"))
            return
        if frame.discarded_bytes and header.get("type") in {ClientType.INPUT.value, ClientType.PASTE.value}:
            # Consumed without retention: rejected as a whole, never partially delivered.
            self._header(connection, ui_v1.result(
                raw_id, False, reason=Reason.PASTE_TOO_LARGE,
                detail=f"{frame.discarded_bytes} bytes exceeds {ui_v1.MAX_PASTE_BYTES}",
                pane=header.get("pane"), size=frame.discarded_bytes))
            return
        try:
            message = ui_v1.parse_client_frame(frame, connection.version)
        except ContractError as exc:
            self._header(connection, ui_v1.result(raw_id, False, reason=Reason.INVALID_MESSAGE, detail=str(exc)))
            return
        try:
            fields = self._dispatch(connection, message)
        except Held as held:
            self._header(connection, ui_v1.result(message.id, False, reason=held.reason, detail=held.detail))
            return
        except Exception as exc:  # a handler failure answers this request; it never stops the backend
            self.stats["handler_errors"] += 1
            traceback.print_exc(file=sys.stderr)
            self._header(connection, ui_v1.result(message.id, False, reason=Reason.INTERNAL_ERROR,
                                                  detail=f"{message.type.value} failed: {type(exc).__name__}: {exc}"))
            return
        if fields is not None:
            self._header(connection, ui_v1.result(message.id, True, **fields))
            if (message.type is ClientType.SHELL_TAB and message.fields["op"] not in ("resize", "input")
                    or message.type in {ClientType.SET_HOST_EXECUTOR, ClientType.DECIDE_HOST_COMMANDS,
                                ClientType.RESTART_PANE, ClientType.KILL_PANE, ClientType.PAUSE,
                                ClientType.RESUME, ClientType.IMPORTANT_DELETE_DB}):
                # The pane is live again / exited now: tell the UI at once, not on the next periodic push (C-D62/C-D63).
                try:
                    self.push_state(self.controller.snapshot())
                except Exception:  # the periodic push follows
                    self.stats["handler_errors"] += 1
                    traceback.print_exc(file=sys.stderr)

    def _require_attached(self, connection: _Connection) -> None:
        if self.attached is not connection:
            raise Held(Reason.NOT_ATTACHED, "attach before sending terminal or control input")

    def _require_primary(self, connection: _Connection, kind: ClientType) -> None:
        if kind in _PRIMARY_ONLY and connection in self.shared:
            raise Held(Reason.NOT_ATTACHED, f"{kind.value} is for the primary attach only")

    @staticmethod
    def _may_control_unattached(connection: _Connection) -> bool:
        """``pause``/``resume`` without attaching (HB-06): only a ``NON_ATTACHED_CONTROL_CLIENTS`` hello name whose
        server-side peer uid is the backend's euid. The name states intent; the uid (and the 0600 socket) is the
        boundary."""
        return (connection.client in ui_v1.NON_ATTACHED_CONTROL_CLIENTS and connection.peer is not None
                and connection.peer[1] == os.geteuid())

    def _is_hub_process(self, connection: _Connection) -> bool:
        """The peer pid read at accept is the verified running Hub's (``hub_peer``); a failing check refuses."""
        if self.hub_peer is None:
            return True
        if connection.peer is None:
            return False
        try:
            return bool(self.hub_peer(connection.peer[0]))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return False

    def _dispatch(self, connection: _Connection, message: ui_v1.ClientMessage) -> dict[str, Any] | None:
        kind, fields, controller = message.type, message.fields, self.controller
        if kind is ClientType.SNAPSHOT:
            snapshot = controller.snapshot()
            return {"snapshot": snapshot if connection is self.attached else self._public(snapshot)}
        if kind is ClientType.SHARE_ATTACH:
            return self._share_attach(connection, message)
        if kind is ClientType.SHARE_DETACH:
            if connection not in self.shared:
                raise Held(Reason.NOT_ATTACHED, "this connection is not a shared attachment")
            self.shared.remove(connection)
            return {"detached": True}
        if kind is ClientType.ATTACH:
            if connection in self.shared:
                raise Held(Reason.INVALID_MESSAGE, "a shared attachment cannot attach; share_detach first")
            if self.attached is not None and self.attached is not connection:
                raise Held(Reason.ATTACHED_ELSEWHERE, "another UI client is attached")
            if self.attached is None:
                self.attached = connection
                self.stats["attaches"] += 1
                controller.on_attach(fields["size"])
            self._header(connection, ui_v1.result(message.id, True, snapshot=controller.snapshot()))
            for chunk in controller.replay():
                self._send(connection, ui_v1.encode_display(chunk, replay=True))
            tabs = getattr(controller, "shell_tabs", None)
            if tabs is not None:
                for chunk in tabs.replay():
                    self._send(connection, ui_v1.encode_display(chunk, replay=True))
            return None
        if kind is ClientType.DETACH:
            self._require_primary(connection, kind)
            self._require_attached(connection)
            self._detach(connection)
            return {"detached": True}
        if kind is ClientType.SHUTDOWN_REQUEST:
            return controller.shutdown_request()
        if kind is ClientType.SHUTDOWN_CONFIRM:
            return controller.shutdown_confirm(fields["token"])
        if kind is ClientType.CONFIRM_BOOT:
            return controller.confirm_boot(fields["boot_id"])
        if kind in (ClientType.IMPORTANT_ARCHIVE_CLOSE, ClientType.IMPORTANT_DELETE_DB):
            # These user-only actions are reachable from the product CLI, not
            # an attached pane or any bridge tool.
            if connection.client != "workbench-cli":
                raise Held(Reason.INVALID_MESSAGE, "important-log mutation requires the user CLI")
            if kind is ClientType.IMPORTANT_ARCHIVE_CLOSE:
                return {"result": controller.important_archive_close(fields["subject_kind"], fields["subject_id"])}
            return {"result": controller.important_delete_db(fields["db_uuid"])}
        if kind is ClientType.RAW_QUERY:
            return {"result": controller.raw_query(fields["source_kind"], fields["source_id"],
                                                   fields["offset"], fields["limit"])}
        if kind is ClientType.RAW_STATUS:
            return {"result": controller.raw_status()}
        if kind in _HUB_ONLY:
            if not self._may_control_unattached(connection) or (
                    kind in _HUB_PROCESS_ONLY and not self._is_hub_process(connection)):
                raise Held(Reason.NOT_ATTACHED, f"{kind.value} is a Workbench Hub request")
            if kind is ClientType.INBOX_NOTICE:
                return controller.inbox_notice(fields["request_id"], fields["delivery_id"], fields["event"],
                                               fields["fields"])
            if kind is ClientType.TASK_STATUS:
                return controller.task_status(fields["task_ids"], fields["detail"])
            return controller.cancel_task(fields["task_id"], fields["request_id"], fields["expect"],
                                          fields["reason"])
        if connection in self.shared:
            self._require_primary(connection, kind)
        elif not (kind in _UNATTACHED_CONTROL and self._may_control_unattached(connection)):
            self._require_attached(connection)
        if kind is ClientType.SHELL_TAB:
            self._require_attached(connection)
            return controller.shell_tab(fields)
        if kind in {ClientType.INPUT, ClientType.PASTE}:
            data = message.payload
            if len(data) > ui_v1.MAX_PASTE_BYTES:
                raise Held(Reason.PASTE_TOO_LARGE, f"{len(data)} bytes exceeds {ui_v1.MAX_PASTE_BYTES}")
            refused = controller.admit(fields["pane"], data, kind.value)
            if refused is not None:
                raise Held(*refused)
            return {"pane": fields["pane"].value, "accepted_bytes": len(data)}
        if kind is ClientType.RESIZE:
            if connection in self.shared:
                # WBX-E1 (WBX-D60): the attached UI owns the size; decided here on the loop, so a web resize never
                # wins over a UI that attached first
                if fields["pane"] is None:
                    raise Held(Reason.INVALID_MESSAGE, "a shared attachment's resize names its pane")
                if self.attached is not None:
                    raise Held(Reason.RESIZE_OWNED_BY_UI, "the attached UI owns the pane size")
            controller.resize(fields["pane"], fields["rows"], fields["cols"])
            return {}
        if kind is ClientType.FOCUS:
            controller.set_focus(fields["pane"])
            return {"focus": fields["pane"].value}
        if kind is ClientType.RESTART_PANE:
            return controller.restart_pane(fields["pane"])
        if kind is ClientType.KILL_PANE:
            return controller.kill_pane(fields["pane"])
        if kind is ClientType.STOP_COMMAND:
            return self._start_stop(connection, message.id, fields["command_id"])
        if kind is ClientType.DECIDE_HOST_COMMANDS:
            return {"host_control": controller.decide_host_commands(fields["approval_id"], fields["approve"])}
        if kind is ClientType.SET_HOST_EXECUTOR:
            return {"host_control": controller.set_host_executor(fields["executor"], fields["epoch"])}
        if kind is ClientType.TAKEOVER_REQUEST:
            return {"shell": controller.takeover_request()}
        if kind is ClientType.TAKEOVER_CONFIRM:
            return {"shell": controller.takeover_confirm()}
        if kind is ClientType.TAKEOVER_CURRENT:
            return {"shell": controller.takeover_current(fields["target"])}
        if kind is ClientType.HANDOFF:
            return {"shell": controller.handoff()}
        if kind is ClientType.PAUSE:
            return controller.pause()
        if kind is ClientType.RESUME:
            return controller.resume(fields["reconciled"])
        raise Held(Reason.UNSUPPORTED_TYPE, f"unsupported type {kind.value}")

    def _share_attach(self, connection: _Connection, message: ui_v1.ClientMessage) -> None:
        """WBX-E1: make a verified Hub connection a shared attachment; answered like ``attach`` (result + snapshot,
        then every pane's replay, then live), without the UI's ``on_attach`` and without touching the attach slot."""
        if not (self._may_control_unattached(connection) and self._is_hub_process(connection)):
            raise Held(Reason.NOT_ATTACHED, "share_attach is a Workbench Hub request")
        if connection is self.attached:
            raise Held(Reason.INVALID_MESSAGE, "the primary attachment cannot also share_attach")
        if connection in self.shared:
            raise Held(Reason.INVALID_MESSAGE, "this connection is already a shared attachment")
        if len(self.shared) >= MAX_SHARED_ATTACHMENTS:
            raise Held(Reason.QUEUE_FULL, f"at most {MAX_SHARED_ATTACHMENTS} shared attachments")
        self.shared.append(connection)
        self._header(connection, ui_v1.result(message.id, True, snapshot=self._public(self.controller.snapshot())))
        for chunk in self.controller.replay():
            self._send(connection, ui_v1.encode_display(chunk, replay=True))

    # -- stop_command (CS-O10) --------------------------------------------
    def _start_stop(self, connection: _Connection, request_id: str, command_id: str) -> dict[str, Any]:
        """Acknowledge at once (``stop.status: stopping``) and run the controller's stop on its own thread; the final
        outcome follows as a second ``result`` frame of the same id with ``final: true`` (``_deliver_stop_finals``)."""
        if self._stops_in_flight >= MAX_STOPS_IN_FLIGHT:
            raise Held(Reason.QUEUE_FULL, "too many stop requests are still in progress")
        self._stops_in_flight += 1
        try:
            threading.Thread(target=self._run_stop, args=(connection, request_id, command_id), daemon=True,
                             name="ui-stop-command").start()
        except Exception as exc:  # e.g. no thread can be started: the slot goes back and the user is told
            self._stops_in_flight -= 1
            raise Held(Reason.INTERNAL_ERROR, f"the stop could not be started: {type(exc).__name__}") from exc
        return {"command_id": command_id, "stop": {"status": "stopping"}}

    def _run_stop(self, connection: _Connection, request_id: str, command_id: str) -> None:
        try:
            outcome = self.controller.stop_command(command_id)
        except Exception as exc:  # the user still gets a final outcome, and it is never a success
            traceback.print_exc(file=sys.stderr)
            outcome = {"status": "error", "reason": "internal_error", "command_id": command_id,
                       "detail": f"stop failed: {type(exc).__name__}"}
        self._stop_finals.put((connection, request_id, command_id, outcome))

    def _send_stop_final(self, connection: _Connection, request_id: str, command_id: str,
                         outcome: dict[str, Any]) -> None:
        """Queue the final result; an outcome that cannot be encoded is sent as ``stop.status: error`` instead, so
        the user still gets an answer (never a success) and the loop never dies on a controller's value."""
        try:
            frame = ui_v1.encode_frame(ui_v1.result(request_id, True, final=True, command_id=command_id,
                                                    stop=outcome))
        except Exception:  # ContractError for a value that is not JSON; anything else is as bad
            traceback.print_exc(file=sys.stderr)
            frame = ui_v1.encode_frame(ui_v1.result(
                request_id, True, final=True, command_id=command_id,
                stop={"status": "error", "reason": "unencodable_outcome", "command_id": command_id}))
        self._send(connection, frame)

    def _deliver_stop_finals(self) -> None:
        delivered = False
        while True:
            try:
                connection, request_id, command_id, outcome = self._stop_finals.get_nowait()
            except queue.Empty:
                break
            self._stops_in_flight -= 1
            delivered = True
            if connection in self.connections and not connection.closing:  # a client that left misses it
                self._send_stop_final(connection, request_id, command_id, outcome)
        if delivered and self._attachments():
            try:  # the command's state changed: tell the UI at once, not on the next periodic push
                self.push_state(self.controller.snapshot())
            except Exception:
                self.stats["handler_errors"] += 1
                traceback.print_exc(file=sys.stderr)

    # -- shutdown --------------------------------------------------------
    def stop_accepting(self) -> None:
        if self.listener is not None:
            self.listener.close()
            self.listener = None
            self._unlink()

    def flush(self, timeout: float) -> None:
        """Send what is already queued (e.g. the shutdown confirm's answer) without reading new requests."""
        deadline = time.monotonic() + timeout
        while True:
            pending = [c for c in self.connections if c.outbound]
            remaining = deadline - time.monotonic()
            if not pending or remaining <= 0:
                return
            try:
                writable = select.select([], pending, [], min(remaining, 0.05))[1]
            except InterruptedError:
                continue
            for connection in writable:
                self._write(connection)

    def close(self, final: dict[str, Any] | None = None, *, flush_timeout: float = 2.0) -> None:
        self.stop_accepting()
        header = {"v": ui_v1.VERSION, "type": ServerType.CLOSING.value, "reason": Reason.BACKEND_SHUTDOWN.value}
        if final is not None:
            header["result"] = final
        for connection in self.connections:
            if connection.version is not None and not connection.closing:
                self._header(connection, header)
            connection.closing = True
        deadline = time.monotonic() + flush_timeout
        while any(c.outbound for c in self.connections) and time.monotonic() < deadline:
            self.poll(0.02)
        for connection in list(self.connections):
            self._drop(connection)

    def _unlink(self) -> None:
        try:
            current = self.path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(current.st_mode) and (current.st_dev, current.st_ino) == self._identity:
            self.path.unlink()
