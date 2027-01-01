"""Append-only Google Sheets mailbox for any durable RPC handler.

The mailbox is trusted, not an authentication boundary. A single worker owns
Responses; all requests use fresh IDs, and retries keep identical arguments.
"""
import hashlib
import json
import re
import time
from dataclasses import dataclass

from .transport import PollSchedule, serve_loop

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
OP = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
DIGEST = re.compile(r"[a-f0-9]{64}")
REQUEST_HEADER = ["ID", "Operation", "Arguments", "Status"]
RESPONSE_HEADER = ["ID", "Result", "Status", "Part", "Parts", "SHA256", "RequestSHA256"]
CHUNK_SIZE = 12000
COMPACT_CHUNK_SIZE = 24000  # At most 48,000 UTF-16 code units per cell.
MAX_RESPONSE = 1_000_000
# Keep one coalesced Responses append comfortably below the Sheets API request
# limit, even when compact UTF-8 text expands to several bytes per character.
MAX_APPEND_CHARS = 1_000_000
# Flush buffered answers once a cycle has been running long enough that a call
# probably blocked, so slow work does not hold earlier replies until the batch end.
APPEND_FLUSH_SECONDS = 1.0
# Gateway paging threshold for this transport: responses are already split into
# rows, so a batch of file reads fits one round instead of several page requests.
PAGING_THRESHOLD = 100_000
MAX_ROWS = 4000
MAX_REQUEST = 48000
IDLE_AUDIT_SECONDS = 30
MAX_BATCH = 8  # requests answered per poll cycle; a full tools.batch fits one round
WARN_ROWS = 3000  # Per tab, header excluded; 0 disables the warning.
WARN_INTERVAL = 600


def spreadsheet_id(value):
    if not isinstance(value, str):
        raise ValueError("invalid spreadsheet ID")
    match = re.fullmatch(r"https://docs\.google\.com/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]{1,160})(?:/[^\s]*)?", value)
    if match:
        return match[1]
    if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
        return value
    raise ValueError("invalid spreadsheet ID or link")


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def decode(value):
    return json.loads(value, object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


def _rows(values, header):
    if not values or values[0] != header:
        raise ValueError("mailbox header mismatch")
    if len(values) > MAX_ROWS + 1:
        raise ValueError("mailbox full; archive and rotate before continuing")
    for row in values[1:]:
        if any(cell != "" for cell in row):
            if len(row) != len(header):
                raise ValueError("incomplete mailbox row")
            yield row


def requests_from(values, quarantine=None):
    """Parse pending requests.

    Strict by default: any bad row raises. With a ``quarantine`` dict the bad
    request is isolated instead: its ID (every variant of it) is never executed,
    the reason is recorded, and other requests stay serviceable. Structural
    damage (header, incomplete row, mailbox full) always raises.
    """
    requests, bad = {}, {}
    for rid, op, args, status in _rows(values, REQUEST_HEADER):
        try:
            if not isinstance(rid, str) or not ID.fullmatch(rid):
                raise ValueError("invalid request ID")
            if not isinstance(op, str) or not OP.fullmatch(op) or len(op) > 100:
                raise ValueError("invalid operation")
            if status != "PENDING" or not isinstance(args, str) or len(args) > MAX_REQUEST:
                raise ValueError("invalid request arguments or status")
            arguments = decode(args)
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be a JSON object")
            raw = canonical({"op": op, "args": arguments})
            if len(raw) > MAX_REQUEST:
                raise ValueError("request exceeds transport limit")
            if rid in requests and requests[rid] != raw:
                raise ValueError("conflicting request ID")
        except ValueError as exc:
            if quarantine is None:
                raise
            if isinstance(rid, str) and ID.fullmatch(rid):
                bad[rid] = str(exc)
            else:
                quarantine[""] = str(exc)  # all rows without a usable ID share one diagnostic
            continue
        requests[rid] = raw
    for rid, reason in bad.items():
        requests.pop(rid, None)  # one bad variant poisons the ID: execute none of them
        quarantine[rid] = reason
    return requests


def response_rows(rid, raw, result, *, compact=False):
    if not isinstance(result, dict):
        raise ValueError("RPC handler must return an object")
    size = COMPACT_CHUNK_SIZE if compact else CHUNK_SIZE
    payload = canonical(result)
    if compact:
        # Keep request encoding and request hashes unchanged. Only the wire
        # representation of the reply changes; old ASCII replies remain valid.
        candidate = json.dumps(result, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
        try:
            candidate.encode("utf-8")
        except UnicodeEncodeError:
            pass  # Preserve escaped lone surrogates rather than sending invalid UTF-8.
        else:
            payload = candidate
    if len(payload) > MAX_RESPONSE:
        payload = canonical({"error": "transport_response_too_large"})
        result = {"error": "transport_response_too_large"}
    chunks = [payload[i:i + size] for i in range(0, len(payload), size)]
    status = "ERROR" if "error" in result else "DONE"
    checksum, request_hash = digest(payload), digest(raw)
    return [[rid, chunk, status, i + 1, len(chunks), checksum, request_hash]
            for i, chunk in enumerate(chunks)]


def responses_from(values):
    groups = {}
    for rid, chunk, status, part, total, checksum, request_hash in _rows(values, RESPONSE_HEADER):
        if (not isinstance(rid, str) or not ID.fullmatch(rid)
                or not isinstance(chunk, str) or not 1 <= len(chunk) <= COMPACT_CHUNK_SIZE
                or status not in ("DONE", "ERROR")
                or type(part) not in (int, float) or type(total) not in (int, float)
                or int(part) != part or int(total) != total
                or not 1 <= part <= total <= (MAX_RESPONSE + CHUNK_SIZE - 1) // CHUNK_SIZE
                or not isinstance(checksum, str) or not DIGEST.fullmatch(checksum)
                or not isinstance(request_hash, str) or not DIGEST.fullmatch(request_hash)):
            raise ValueError("invalid response row")
        part, total = int(part), int(total)
        meta = (status, total, checksum, request_hash)
        current_meta, parts = groups.setdefault(rid, (meta, {}))
        if current_meta != meta or (part in parts and parts[part] != chunk):
            raise ValueError("conflicting response rows")
        parts[part] = chunk
    complete = {}
    for rid, (meta, parts) in groups.items():
        status, total, checksum, request_hash = meta
        if len(parts) != total:
            # A single append is atomic. An incomplete result indicates manual
            # editing or damage: do not run the tool again to repair it.
            raise ValueError("incomplete response; inspect mailbox before resuming")
        payload = "".join(parts[index] for index in range(1, total + 1))
        if digest(payload) != checksum or len(payload) > MAX_RESPONSE:
            raise ValueError("response integrity mismatch")
        result = decode(payload)
        if not isinstance(result, dict) or ("ERROR" if "error" in result else "DONE") != status:
            raise ValueError("invalid response status")
        complete[rid] = (request_hash, result)
    return complete


@dataclass
class _PollSnapshot:
    request_rows: list
    response_metadata: list
    completed: dict


def _response_metadata(rows):
    return [(row[0], *row[2:]) if any(cell != "" for cell in row) else () for row in rows]


def _chars(rows):
    return sum(len(str(cell)) for row in rows for cell in row)


class SheetsTransport:
    def __init__(self, session, spreadsheet, *, compact=False, report=None, idle_fast=False,
                 incremental=None, warn_rows=WARN_ROWS, spill=0, spill_folder=None):
        if type(warn_rows) is not int or not 0 <= warn_rows <= MAX_ROWS:
            raise ValueError("invalid warning threshold")
        if type(spill) is not int or not 0 <= spill <= MAX_RESPONSE:
            raise ValueError("invalid spill threshold")
        if spill_folder is not None and (
                not isinstance(spill_folder, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", spill_folder)):
            raise ValueError("invalid spill folder")
        self.warn_rows = warn_rows
        self.spill = spill
        self.spill_folder = spill_folder
        self._request_count = self._request_chars = self._response_chars = 0
        self._warned = None
        self.session = session
        self.compact = compact
        self.report = report
        self.last_stats = None
        self.idle_fast = idle_fast
        # Preserve the legacy idle-only mode when callers expressly select it.
        self.incremental = not idle_fast if incremental is None else incremental
        self._poll_cache = None
        self._idle_signature = None
        self._last_full = None
        self.quarantined = None
        self._quarantine_seen = set()
        self._idle_stats = None
        self._read_calls = 0
        self._read_bytes = 0
        self.id = spreadsheet_id(spreadsheet)
        self.url = "https://sheets.googleapis.com/v4/spreadsheets/" + self.id

    def _read_ranges(self, *names):
        response = self.session.get(
            self.url + "/values:batchGet",
            params=[("ranges", name) for name in names] + [("valueRenderOption", "FORMULA")],
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        self._read_calls += 1
        body = getattr(response, "content", None)
        self._read_bytes += len(body) if isinstance(body, bytes) else len(canonical(payload).encode("utf-8"))
        ranges = payload.get("valueRanges", [])
        if len(ranges) != len(names):
            raise ValueError("mailbox sheets missing")
        return [item.get("values", []) for item in ranges]

    @staticmethod
    def _signature(request_rows, response_ids, response_meta):
        # Metadata is a change detector, not a proof of response integrity.
        return digest(canonical([request_rows, response_ids, response_meta]))

    def _forget_idle(self):
        self._idle_signature = None
        self._idle_stats = None

    def _checked_requests(self, request_rows, completed, isolate):
        self.quarantined = {} if isolate else None
        requests = requests_from(request_rows, self.quarantined)
        for rid, raw in list(requests.items()):
            if rid in completed and completed[rid] != digest(raw):
                if not isolate:
                    raise ValueError("completed request was modified")
                del requests[rid]  # already completed under the original text: never run it again
                self.quarantined[rid] = "completed request was modified"
        return requests

    def invalidate(self):
        """Drop cached mailbox state after rows were moved outside ``append``."""
        self._forget_idle()
        self._poll_cache = None

    def snapshot(self, isolate=False):
        # Preparation, migration and explicit readback always validate the full payload.
        self._forget_idle()
        self._poll_cache = None
        request_rows, response_rows_raw = self._read_ranges("Requests!A1:D", "Responses!A1:G")
        responses = responses_from(response_rows_raw)
        self._measure_requests(request_rows)
        self._response_chars = _chars(response_rows_raw[1:])
        completed = {rid: response[0] for rid, response in responses.items()}
        requests = self._checked_requests(request_rows, completed, isolate)
        count = len(response_rows_raw) - 1
        self._last_full = time.monotonic()
        if isolate and self.incremental:
            self._poll_cache = _PollSnapshot(request_rows, _response_metadata(response_rows_raw), completed)
        if self.idle_fast and not self.incremental and not (set(requests) - set(responses)):
            # Sheets trims empty trailing cells and rows in each returned range.
            ids = [row[:1] for row in response_rows_raw]
            meta = [row[2:] for row in response_rows_raw]
            for values in (ids, meta):
                while values and not any(cell != "" for cell in values[-1]):
                    values.pop()
            self._idle_signature = self._signature(request_rows, ids, meta)
            self._idle_stats = {"requests": len(requests), "pending": 0,
                                "response_rows": count, "max_rows": MAX_ROWS,
                                "request_rows": self._request_count,
                                "chars": self._request_chars + self._response_chars,
                                "oldest_pending": None}
        return requests, responses, count

    def _incremental_poll(self):
        cache = self._poll_cache
        if cache is None or time.monotonic() - self._last_full >= IDLE_AUDIT_SECONDS:
            return None
        try:
            requests, ids, result_header, meta = self._read_ranges(
                "Requests!A1:D", "Responses!A1:A", "Responses!B1", "Responses!C1:G")
            if (requests[:len(cache.request_rows)] != cache.request_rows or
                    result_header != [[RESPONSE_HEADER[1]]] or len(ids) != len(meta) or
                    any(len(rid) > 1 for rid in ids) or
                    any(type(cell) is bool for fields in meta for cell in fields) or
                    [tuple(rid + fields) for rid, fields in zip(ids, meta)] != cache.response_metadata):
                return None
            checked = self._checked_requests(requests, cache.completed, True)
            if self.quarantined:
                return None
        except ValueError:
            return None  # The full parser owns structural errors and quarantine decisions.
        except Exception:
            self._poll_cache = None
            raise
        cache.request_rows = requests
        self._measure_requests(requests)
        return checked, cache.completed, len(meta) - 1

    def _unchanged_idle(self):
        if (not self.idle_fast or self._idle_signature is None or self._last_full is None
                or time.monotonic() - self._last_full >= IDLE_AUDIT_SECONDS):
            return False
        # Avoid downloading historical Result cells during idle cycles only.
        # A new request, metadata change or periodic deadline forces a full
        # snapshot BEFORE execution. Never use cached response data to act.
        try:
            rows, ids, meta = self._read_ranges("Requests!A1:D", "Responses!A1:A", "Responses!C1:G")
            same = self._signature(rows, ids, meta) == self._idle_signature
        except Exception:
            self._forget_idle()
            raise
        if not same:
            self._forget_idle()
        return same

    def append(self, sheet, rows):
        if sheet not in ("Requests", "Responses"):
            raise ValueError("unsupported mailbox sheet")
        width = "D" if sheet == "Requests" else "G"
        self._forget_idle()
        self._poll_cache = None  # A failed or ambiguous append always forces a new full read.
        response = self.session.post(
            self.url + "/values/" + sheet + "!A1:" + width + ":append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json={"majorDimension": "ROWS", "values": rows}, timeout=30,
        )
        response.raise_for_status()

    def _append_responses(self, rows):
        if not rows:
            return
        cached = self._poll_cache
        self.append("Responses", rows)
        self._response_chars += _chars(rows)
        # The worker is the sole response writer. These are expected rows, not
        # evidence of present contents: the next poll checks their metadata.
        if cached is not None:
            cached.response_metadata.extend(_response_metadata(rows))
            cached.completed.update((row[0], row[6]) for row in rows)
            self._poll_cache = cached

    def _append_response(self, rows):
        self._append_responses(rows)

    def _measure_requests(self, rows):
        self._request_count = max(0, len(rows) - 1)
        self._request_chars = _chars(rows[1:])

    def _warn_usage(self):
        """Warn, with mailbox diagnostics, while a tab is at the row threshold."""
        if not self.report:
            return
        stats = self.last_stats
        high = bool(self.warn_rows) and max(
            stats["request_rows"], stats["response_rows"]) >= self.warn_rows
        now = time.monotonic()
        if not high:
            self._warned = None
            return
        if self._warned is not None and now - self._warned < WARN_INTERVAL:
            return
        self._warned = now
        self.report(
            f"Sheets | mailbox | request_rows={stats['request_rows']} "
            f"response_rows={stats['response_rows']} max_rows={MAX_ROWS} "
            f"chars={stats['chars']} oldest_pending={stats['oldest_pending'] or '-'}"
            " | WARNING: nearly full; rotate (--archive-sheets) or use a fresh sheet")

    def _answer_quarantined(self, responses):
        """Report each quarantined ID once; answer a still-unanswered one with an ERROR row.

        The ID is never executed. The error tells the model to resend under a new ID,
        and the mailbox keeps serving every other request.
        """
        rows_to_append = []
        for rid, reason in sorted(self.quarantined.items()):
            if (rid, reason) not in self._quarantine_seen:
                self._quarantine_seen.add((rid, reason))
                if self.report:
                    self.report(f"Sheets | kwarantanna | {rid or '(brak ID)'} | {reason}")
            if rid and rid not in responses:
                rows = response_rows(rid, canonical({"op": "quarantine", "args": {}}),
                                     {"error": "request_id_conflict", "reason": reason}, compact=self.compact)
                rows_to_append.extend(rows)
                responses[rid] = rows[0][6]
        if rows_to_append:
            self._append_response(rows_to_append)
        return len(rows_to_append)

    def poll(self, gateway, *, limit=1):
        if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
            raise ValueError("invalid poll limit")
        started = time.monotonic()
        self._read_calls = self._read_bytes = 0
        if self._unchanged_idle():
            self.last_stats = dict(self._idle_stats, read_mode="metadata",
                                   read_calls=self._read_calls, read_bytes=self._read_bytes)
            self._warn_usage()
            return 0
        incremental = self._incremental_poll() if self.incremental else None
        if incremental is None:
            requests, decoded, existing_rows = self.snapshot(isolate=True)
            responses = {rid: response[0] for rid, response in decoded.items()}
        else:
            requests, responses, existing_rows = incremental
        existing_rows += self._answer_quarantined(responses)
        read_ms = round((time.monotonic() - started) * 1000)
        size = COMPACT_CHUNK_SIZE if self.compact else CHUNK_SIZE
        count = 0
        unresolved = [rid for rid in requests if rid not in responses]  # sheet order
        pending = len(unresolved)
        self.last_stats = {"requests": len(requests), "pending": pending,
                           "response_rows": existing_rows, "max_rows": MAX_ROWS,
                           "read_mode": "incremental" if incremental is not None else "full",
                           "read_calls": self._read_calls, "read_bytes": self._read_bytes,
                           "quarantined": sorted(k for k in self.quarantined if k),
                           "request_rows": self._request_count,
                           "chars": self._request_chars + self._response_chars,
                           "oldest_pending": unresolved[0] if unresolved else None}
        self._warn_usage()
        max_reply_rows = (MAX_RESPONSE + size - 1) // size
        outbox = []
        outbox_chars = 0
        outbox_started = None
        answers = []

        def flush():
            nonlocal outbox, outbox_chars, outbox_started, answers, existing_rows
            if not outbox:
                return
            # On an ambiguous append, the next poll re-reads both tabs.
            # The durable handler must replay the same result for the same ID.
            write_started = time.monotonic()
            self._append_responses(outbox)
            write_ms = round((time.monotonic() - write_started) * 1000)
            existing_rows += len(outbox)
            if self.report:
                for item_rid, item_rows, item_rpc_ms in answers:
                    self.report(
                        f"Sheets | {item_rid} | {item_rows[0][2]} | parts={len(item_rows)} | "
                        f"chars={sum(len(row[1]) for row in item_rows)} | "
                        f"read={read_ms}ms rpc={item_rpc_ms}ms write={write_ms}ms")
            outbox = []
            outbox_chars = 0
            outbox_started = None
            answers = []

        for rid, raw in requests.items():
            if rid in responses:
                continue
            # No execution if there is not room even for a maximum-sized reply.
            if existing_rows + len(outbox) + max_reply_rows > MAX_ROWS:
                flush()
                raise ValueError("mailbox full; rotate before executing new requests")
            if outbox and time.monotonic() - outbox_started >= APPEND_FLUSH_SECONDS:
                flush()
            rpc_started = time.monotonic()
            unpaged = bool(self.spill and hasattr(gateway, "fit"))
            answer = (gateway.handle(rid, raw, page=False) if unpaged
                      else gateway.handle(rid, raw))
            spilled = False
            if self.spill:
                try:
                    from .spill import spill_answer
                    candidate = spill_answer(
                        gateway.db, gateway.channel, self.session, rid, raw, answer,
                        threshold=self.spill, folder=self.spill_folder, report=self.report)
                    spilled = candidate is not answer
                    answer = candidate
                except Exception as exc:
                    # Drive may be unavailable or lack permission; the normal
                    # Responses rows are still complete and authoritative.
                    if self.report:
                        self.report("Sheets | %s | spill failed: %s"
                                    % (rid, type(exc).__name__))
            if unpaged and not spilled:
                answer = gateway.fit(rid, answer)
            rows = response_rows(rid, raw, answer, compact=self.compact)
            rpc_ms = round((time.monotonic() - rpc_started) * 1000)
            row_chars = _chars(rows)
            if outbox and outbox_chars + row_chars > MAX_APPEND_CHARS:
                flush()
            if not outbox:
                outbox_started = rpc_started
            outbox.extend(rows)
            outbox_chars += row_chars
            answers.append((rid, rows, rpc_ms))
            count += 1
            if time.monotonic() - outbox_started >= APPEND_FLUSH_SECONDS:
                flush()
            if count >= limit:
                break
        flush()
        if count:
            self.last_stats.update(
                pending=pending - count, response_rows=existing_rows,
                chars=self._request_chars + self._response_chars,
                oldest_pending=unresolved[count] if count < pending else None)
        return count

    def serve(self, gateway, *, once=False, stop=None, reload=None, log=None,
              schedule=None, adaptive=False, on_idle=None):
        """Poll the Sheets mailbox until stopped or reloaded.

        One cycle answers up to ``MAX_BATCH`` queued requests from a single
        verified read, so a model that queues several rows does not wait for a
        polling interval per row. Ready answers are coalesced into one Responses
        append (bounded by ``MAX_APPEND_CHARS``). ``adaptive`` keeps the fixed
        3 s interval as the default. The optional
        ``on_idle`` callback runs after an idle poll, so a caller can mirror
        large completed responses without delaying the mailbox write.
        """
        return serve_loop(
            lambda: self.poll(gateway, limit=MAX_BATCH),
            once=once, stop=stop, reload=reload, log=log or self.report,
            schedule=schedule or PollSchedule(adaptive=adaptive),
            stats=lambda: self.last_stats, on_idle=on_idle,
        )


def create_mailbox(session, title):
    def tab(name, header):
        return {"properties": {"title": name, "gridProperties": {"frozenRowCount": 1}},
                "data": [{"startRow": 0, "startColumn": 0, "rowData": [
                    {"values": [{"userEnteredValue": {"stringValue": cell}} for cell in header]}
                ]}]}
    response = session.post("https://sheets.googleapis.com/v4/spreadsheets",
                            json={"properties": {"title": title}, "sheets": [
                                tab("Requests", REQUEST_HEADER),
                                tab("Responses", RESPONSE_HEADER),
                            ]}, timeout=30)
    response.raise_for_status()
    return spreadsheet_id(response.json()["spreadsheetId"])
