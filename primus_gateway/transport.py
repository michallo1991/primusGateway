"""Bounded polling policy and cooperative transport loop.

The policy is transport-neutral: it decides how long to wait after a
successful poll, a locked local journal or a retryable cloud error. The loop
only needs a callable that performs one poll and returns the number of
completed requests. It never decides when a mailbox operation is safe; the
durable journal remains authoritative.
"""
import sqlite3
import time


def _requested(callback):
    if callback is None:
        return False
    try:
        return bool(callback())
    except OSError:
        return False


def _emit(log, message):
    if log is None:
        return
    if callable(log):
        log(message)
    else:
        log.info(message)


def retryable_status(status):
    """Network/auth errors with these HTTP statuses are worth retrying."""
    return status is None or status >= 500 or status in (409, 429)


def retry_after(headers):
    value = (headers or {}).get("Retry-After")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


class PollSchedule:
    """Bounded local polling policy; does not decide when game time advances.

    ``adaptive`` mirrors the campaign Gateway experiment: 2 s after recent
    activity, 3 s after two idle minutes and 6 s after ten. Fixed mode keeps
    the historic 3 s interval so existing deployments do not change behavior.
    """

    def __init__(self, *, adaptive=False, now=0, interval=3):
        self.adaptive = adaptive
        self.interval = interval
        self.last_activity = now
        self.failure_delay = 0

    def success(self, now, *, completed, pending, read_calls, read_mode=None):
        self.failure_delay = 0
        if not self.adaptive:
            return self.interval
        if completed or pending:
            self.last_activity = now
        idle = max(0, now - self.last_activity)
        interval = 2 if idle < 120 else 3 if idle < 600 else 6
        # A metadata change may need two reads in one poll. Pace the next
        # poll by actual reads to target roughly 30 reads/minute per worker.
        return max(interval, 2 * max(1, read_calls))

    def locked(self):
        return max(5, self.failure_delay)

    def failed(self, status=None, retry_after=None):
        floor = 15 if status == 429 else 6
        self.failure_delay = min(60, max(floor, self.failure_delay * 2))
        if isinstance(retry_after, str):
            retry_after = (int(retry_after)
                           if retry_after.isascii() and retry_after.isdecimal()
                           else None)
        if isinstance(retry_after, int) and not isinstance(retry_after, bool):
            self.failure_delay = max(self.failure_delay, min(3600, retry_after))
        return self.failure_delay


def serve_loop(
    poll,
    *,
    once=False,
    stop=None,
    reload=None,
    log=None,
    schedule=None,
    stats=None,
    on_idle=None,
    sleep=time.sleep,
    clock=time.monotonic,
):
    """Run ``poll`` until stopped or reloaded.

    ``poll()`` returns the number of completed requests. ``stop`` and
    ``reload`` are optional callables; both are checked before each cycle and
    once per second during a backoff. ``on_idle`` runs after a successful poll
    that completed no requests (for best-effort archive/readback work).

    Returns ``"reload"``, ``"stop"`` or ``"once"``. The caller decides the
    process exit code; a reload should normally exit with code 75 so a
    supervisor can restart the worker after an update.
    """
    try:
        from requests import RequestException
    except ImportError:  # Optional Google dependency.
        class RequestException(Exception):
            pass
    try:
        from google.auth.exceptions import RefreshError, TransportError
        refresh_errors = (RefreshError,)
        network_errors = (RequestException, TransportError, RefreshError)
    except ImportError:  # Optional Google dependency.
        refresh_errors = ()
        network_errors = (RequestException,)

    schedule = schedule or PollSchedule(now=clock())
    last_report = None
    last_delay = None

    while not _requested(stop) and not _requested(reload):
        try:
            started = clock()
            count = poll()
            finished = clock()
            values = stats() if callable(stats) else (stats or {})
            values = values or {}
            pending = values.get("pending", 0)
            read_calls = values.get("read_calls", 1)
            read_mode = values.get("read_mode")
            delay = schedule.success(
                finished, completed=count, pending=pending, read_calls=read_calls,
                read_mode=read_mode,
            )
            if on_idle is not None and count == 0:
                try:
                    on_idle()
                except Exception as exc:  # Best-effort maintenance only.
                    _emit(log, "MAINTENANCE | %s" % type(exc).__name__)
            if log is not None and (
                count or last_report is None or finished - last_report >= 60
                or delay != last_delay
            ):
                details = ["ONLINE", "responses=%d" % count,
                           "cycle=%.3f s" % (finished - started)]
                if values:
                    details.append("pending=%d" % pending)
                    if read_mode:
                        details.append("read=%s" % read_mode)
                    if "read_calls" in values:
                        details.append("reads=%d" % read_calls)
                    if "read_bytes" in values:
                        details.append("bytes=%d" % values["read_bytes"])
                details.append("next=%d s" % delay)
                _emit(log, " | ".join(details))
                last_report = finished
            last_delay = delay
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            delay = schedule.locked()
            _emit(log, "JOURNAL | local write in progress; retry in %d s" % delay)
        except network_errors as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if (once or not retryable_status(status)
                    or isinstance(exc, refresh_errors) and not getattr(exc, "retryable", False)):
                raise
            headers = getattr(getattr(exc, "response", None), "headers", None) or {}
            delay = schedule.failed(status, retry_after(headers))
            _emit(log, "TRANSPORT | %s; retry in %d s"
                  % (status or type(exc).__name__, delay))
        if once:
            return "once"
        for _ in range(delay):
            if _requested(stop):
                return "stop"
            if _requested(reload):
                return "reload"
            sleep(1)
    return "reload" if _requested(reload) else "stop"
