r"""Named-pipe IPC between the (non-admin) MCP server and the (admin)
game-input-daemon.

Wire format: 4-byte big-endian unsigned length prefix, then UTF-8 JSON.

Request shape:
    {"id": <int>, "method": "<name>", "params": {...}}

Response shape (success):
    {"id": <int>, "ok": true,  "result": {...}}

Response shape (error):
    {"id": <int>, "ok": false, "error": "<message>"}

The pipe name is per-user: \\.\pipe\game-input-mcp.<user-sid>. Daemon and
client both derive it from the current user's token, so they always agree
even when daemon runs at high IL via a scheduled task — elevation does not
change the user SID, only the integrity level.
"""
from __future__ import annotations

import itertools
import json
import logging
import queue
import struct
import threading
import time
from typing import Any, Callable

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security
import winerror

PIPE_PREFIX = r"\\.\pipe\game-input-mcp"
_LENGTH_HEADER = struct.Struct(">I")  # 4-byte big-endian unsigned
_MAX_FRAME_BYTES = 8 * 1024 * 1024     # 8 MiB safety cap


# === SID + pipe naming =====================================================

def current_user_sid_str() -> str:
    """SID string of the user owning the current process token.

    Same for elevated and non-elevated processes of the same user — elevation
    changes the integrity level, not the user SID. Daemon (high IL) and client
    (medium IL) of the same logged-in user produce the same string, so they
    pick the same pipe name.
    """
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
    )
    try:
        sid, _attrs = win32security.GetTokenInformation(
            token, win32security.TokenUser
        )
    finally:
        win32api.CloseHandle(token)
    return win32security.ConvertSidToStringSid(sid)


def pipe_name(sid: str | None = None) -> str:
    return f"{PIPE_PREFIX}.{sid or current_user_sid_str()}"


# === Framed read/write =====================================================

class DaemonTimeout(TimeoutError):
    """The daemon did not answer within the read timeout (the request may still
    be running in the daemon)."""


def _wait_readable(handle, deadline: float | None) -> None:
    """Block until the pipe has bytes to read (or is closed, so ReadFile can
    report it), raising DaemonTimeout at ``deadline`` (time.monotonic()).
    Handles are synchronous, so a plain ReadFile cannot time out; polling
    PeekNamedPipe can."""
    if deadline is None:
        return
    delay = 0.0002
    while True:
        try:
            _, available, _ = win32pipe.PeekNamedPipe(handle, 0)
        except pywintypes.error:
            return  # broken/closed: let ReadFile raise the proper EOF
        if available:
            return
        if time.monotonic() >= deadline:
            raise DaemonTimeout("daemon did not answer in time")
        time.sleep(delay)
        delay = min(delay * 2, 0.005)


def _read_exact(handle, n: int, deadline: float | None = None) -> bytes:
    """Read exactly n bytes from a pipe handle, or raise EOFError on close.
    With a deadline, raise DaemonTimeout instead of blocking forever."""
    buf = b""
    while len(buf) < n:
        _wait_readable(handle, deadline)
        try:
            hr, chunk = win32file.ReadFile(handle, n - len(buf))
        except pywintypes.error as e:
            if e.winerror in (winerror.ERROR_BROKEN_PIPE,
                              winerror.ERROR_PIPE_NOT_CONNECTED):
                raise EOFError("pipe closed by peer") from e
            raise
        if not chunk:
            raise EOFError("pipe closed by peer (empty read)")
        buf += chunk
    return buf


def read_frame(handle, timeout_s: float | None = None) -> dict:
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    header = _read_exact(handle, _LENGTH_HEADER.size, deadline)
    (length,) = _LENGTH_HEADER.unpack(header)
    if length == 0:
        return {}
    if length > _MAX_FRAME_BYTES:
        raise ValueError(f"frame too large: {length} bytes")
    payload = _read_exact(handle, length, deadline)
    return json.loads(payload.decode("utf-8"))


def write_frame(handle, obj: dict) -> None:
    payload = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    win32file.WriteFile(handle, _LENGTH_HEADER.pack(len(payload)) + payload)


# === Client =================================================================

class DaemonUnavailable(RuntimeError):
    """Pipe not present — daemon is not running. Hint user to run install."""


class Client:
    """Thread-safe blocking client. Each call() opens a fresh pipe handle.

    Opening per-call is simpler than maintaining a persistent connection and
    avoids reconnect/heartbeat logic. The pipe is local so connect cost is
    sub-millisecond — negligible vs SendInput latency.
    """

    # Without a bound, a hung daemon handler hangs the caller forever. Calls
    # that legitimately run long (timelines) pass a larger `read_timeout_s`.
    DEFAULT_READ_TIMEOUT_S = 30.0
    # Calls that run inside the daemon for a known time get that time plus this.
    LONG_CALL_SLACK_S = 5.0

    def __init__(self, name: str | None = None) -> None:
        self._name = name or pipe_name()
        self._id_counter = itertools.count(1)
        self._id_lock = threading.Lock()

    def call(self, method: str, **params: Any) -> Any:
        """``read_timeout_s`` is reserved: it bounds the wait for the answer
        (None = unbounded) and is not forwarded to the daemon."""
        read_timeout_s = params.pop("read_timeout_s", self.DEFAULT_READ_TIMEOUT_S)
        with self._id_lock:
            req_id = next(self._id_counter)

        handle = self._connect()
        try:
            write_frame(handle, {"id": req_id, "method": method, "params": params})
            resp = read_frame(handle, read_timeout_s)
        finally:
            try:
                win32file.CloseHandle(handle)
            except pywintypes.error:
                pass

        if resp.get("id") != req_id:
            raise RuntimeError(
                f"protocol error: response id {resp.get('id')} != request id {req_id}"
            )
        if resp.get("ok"):
            return resp.get("result")
        raise RuntimeError(resp.get("error") or "daemon returned error without message")

    def _connect(self):
        # A missing pipe is retried briefly (see client._PipeTransport.NOT_FOUND_GRACE_S).
        deadline = time.monotonic() + 3.0
        attempt = 0
        while True:
            try:
                return win32file.CreateFile(
                    self._name,
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0, None,
                    win32file.OPEN_EXISTING, 0, None,
                )
            except pywintypes.error as e:
                if e.winerror == winerror.ERROR_FILE_NOT_FOUND and time.monotonic() < deadline:
                    time.sleep(0.05)
                    continue
                if e.winerror == winerror.ERROR_FILE_NOT_FOUND:
                    raise DaemonUnavailable(
                        f"daemon pipe {self._name} not found. "
                        f"Run: python -m game_input_mcp.install"
                    ) from e
                if e.winerror == winerror.ERROR_PIPE_BUSY and attempt < 2:
                    attempt += 1
                    win32pipe.WaitNamedPipe(self._name, 1000)
                    continue
                if e.winerror == winerror.ERROR_PIPE_BUSY:
                    raise RuntimeError(f"pipe {self._name} busy after retries") from e
                raise


# === Server (used by daemon.py) ============================================

Handler = Callable[[dict], Any]

log = logging.getLogger("game-input-daemon.ipc")
SLOW_REQUEST_S = 3.0


def expected_duration_s(method: str, params: dict) -> float:
    """How long a request is meant to run, so that only the excess counts as slow."""
    try:
        if method == "run_timeline":
            return max(0.0, float(params.get("total_ms") or 0)) / 1000.0
        if method == "mouse_move_relative":
            return max(0.0, float(params.get("duration_ms") or 0)) / 1000.0
        if method == "act":
            actions = params.get("actions") or []
            total = float(params.get("timeout_ms", 3000)) + float(params.get("gap_ms", 150)) * len(actions)
            total += sum(float(a.get("ms") or 0) + float(a.get("hold_ms") or 0) for a in actions)
            return max(0.0, total) / 1000.0
    except (TypeError, ValueError, AttributeError):
        pass  # malformed: the handler refuses it at once
    return 0.0


class SlowRequestTracer:
    """Which requests are in flight and for how long.

    A request that holds a worker longer than ``threshold_s`` is reported once
    while it runs (with every thread's stack, by the server's monitor) and once
    when it ends, so a stalled daemon leaves the method and the place it hung.
    """

    def __init__(self, threshold_s: float = SLOW_REQUEST_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold_s = threshold_s
        self._clock = clock
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._open: dict[int, tuple[str, float, float]] = {}  # method, started, expected seconds
        self._reported: set[int] = set()

    def begin(self, method: str, expected_s: float = 0.0) -> int:
        token = next(self._ids)
        with self._lock:
            self._open[token] = (method, self._clock(), expected_s)
        return token

    def end(self, token: int) -> tuple[str, float] | None:
        """(method, seconds) when the request ran past the threshold, else None."""
        with self._lock:
            method, started, expected = self._open.pop(token)
            self._reported.discard(token)
        took = self._clock() - started
        return (method, took) if took - expected >= self.threshold_s else None

    def overdue(self) -> list[tuple[str, float]]:
        """Requests past the threshold that were not reported yet."""
        now = self._clock()
        out = []
        with self._lock:
            for token, (method, started, expected) in self._open.items():
                if token not in self._reported and now - started - expected >= self.threshold_s:
                    self._reported.add(token)
                    out.append((method, now - started))
        return out


def format_thread_stacks() -> str:
    import sys
    import traceback

    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        parts.append(f"--- thread {names.get(ident, ident)}\n" + "".join(traceback.format_stack(frame, limit=12)))
    return "\n".join(parts)


class WorkerPool:
    """Threads that stay, so that a request does not start one.

    The interpreter starts a thread with its lock held. When the system is slow
    to create one (seen for seconds around a focus change), the whole process
    stands still. A thread is started only when every worker is busy.
    """

    def __init__(self, target: Callable[[Any], None], size: int = 8) -> None:
        self._target = target
        self._size = size
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._free = 0  # workers without a job, less the jobs still in the queue

    def start(self) -> None:
        for _ in range(self._size):
            self._add_worker()

    def _add_worker(self) -> None:
        with self._lock:
            self._free += 1
        threading.Thread(target=self._run, name="pipe-worker", daemon=True).start()

    def submit(self, item: Any) -> None:
        with self._lock:
            short = self._free <= 0
        if short:
            self._add_worker()
        with self._lock:
            self._free -= 1
        self._jobs.put(item)

    def _run(self) -> None:
        while True:
            item = self._jobs.get()
            try:
                self._target(item)
            except Exception:  # noqa: BLE001 - a worker outlives its request
                log.exception("request worker failed")
            finally:
                with self._lock:
                    self._free += 1


class Server:
    """Multi-instance named-pipe server. Each connection goes to a pooled worker
    thread that handles one request and disconnects.

    The daemon process owns one Server instance and registers handlers via
    register(). The thread model is intentionally simple: one request per
    connection means no in-flight state to manage on disconnect, and matches
    Client which also opens-per-call.
    """

    def __init__(self, name: str | None = None) -> None:
        self._name = name or pipe_name()
        self._handlers: dict[str, Handler] = {}
        self._stop = threading.Event()
        self._tracer = SlowRequestTracer()

    def start_slow_request_watch(self) -> None:
        threading.Thread(target=self._watch_slow_requests, name="slow-request-watch", daemon=True).start()

    def _watch_slow_requests(self) -> None:
        while not self._stop.wait(1.0):
            for method, age in self._tracer.overdue():
                log.warning("request %s still running after %.1f s; thread stacks:\n%s",
                            method, age, format_thread_stacks())

    def register(self, method: str, handler: Handler) -> None:
        self._handlers[method] = handler

    def stop(self) -> None:
        self._stop.set()

    def serve_forever(self, security_attributes) -> None:
        """Block accepting connections until stop() is called.

        `security_attributes` is a win32security.SECURITY_ATTRIBUTES carrying
        the DACL — built in install.py / daemon.py so this module stays
        policy-free.
        """
        def listening_instance():
            return win32pipe.CreateNamedPipe(
                self._name,
                win32pipe.PIPE_ACCESS_DUPLEX,
                win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
                win32pipe.PIPE_UNLIMITED_INSTANCES,
                65536, 65536,
                0,
                security_attributes,
            )

        # The next listening instance is created BEFORE the connected one goes to its
        # worker. Created after (as before), a fast request could finish and close the
        # only instance first: for that moment the pipe name did not exist, and a client
        # opening it got ERROR_FILE_NOT_FOUND ("daemon not found") from a running daemon.
        # Rapid back-to-back calls (a roam's look calibration) hit it mid-capture.
        workers = WorkerPool(self._handle_one)
        workers.start()
        pipe = listening_instance()
        while not self._stop.is_set():
            try:
                win32pipe.ConnectNamedPipe(pipe, None)
            except pywintypes.error:
                win32file.CloseHandle(pipe)
                pipe = listening_instance()
                continue
            connected, pipe = pipe, listening_instance()
            workers.submit(connected)
        win32file.CloseHandle(pipe)

    def _handle_one(self, pipe) -> None:
        try:
            req = read_frame(pipe)
            resp = self._dispatch(req)
            write_frame(pipe, resp)
        except EOFError:
            pass  # client disconnected mid-request, nothing to send
        except Exception as e:  # noqa: BLE001 — last-resort: never crash the worker
            try:
                write_frame(pipe, {
                    "id": 0, "ok": False,
                    "error": f"server crash: {type(e).__name__}: {e}",
                })
            except Exception:
                pass
        finally:
            # Block until the client drains the response, otherwise
            # DisconnectNamedPipe discards the pending write buffer.
            try:
                win32file.FlushFileBuffers(pipe)
            except pywintypes.error:
                pass
            try:
                win32pipe.DisconnectNamedPipe(pipe)
            except pywintypes.error:
                pass
            try:
                win32file.CloseHandle(pipe)
            except pywintypes.error:
                pass

    def _dispatch(self, req: dict) -> dict:
        req_id = req.get("id", 0)
        method = req.get("method")
        params = req.get("params") or {}
        handler = self._handlers.get(method)
        if handler is None:
            return {"id": req_id, "ok": False, "error": f"unknown method: {method}"}
        token = self._tracer.begin(str(method), expected_duration_s(str(method), params))
        try:
            result = handler(params)
            return {"id": req_id, "ok": True, "result": result}
        except Exception as e:  # noqa: BLE001 — pipe is user-DACL locked, verbatim is OK
            import traceback
            tb = traceback.format_exc(limit=8)
            return {
                "id": req_id, "ok": False,
                "error": f"{type(e).__name__}: {e}\n{tb}",
            }
        finally:
            slow = self._tracer.end(token)
            if slow:
                log.warning("request %s took %.1f s", slow[0], slow[1])
