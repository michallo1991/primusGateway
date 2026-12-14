"""Google Docs mailbox transport; independent of any particular plugin."""
import re
import time

from .transport import PollSchedule, serve_loop

DOC_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
MAX_DOCUMENT_CHARS = 500_000


def document_id(value):
    if not isinstance(value, str):
        raise ValueError("invalid Google document link")
    if DOC_ID.fullmatch(value):
        return value
    match = re.fullmatch(
        r"https://docs\.google\.com/document/(?:u/\d+/)?d/([A-Za-z0-9_-]{1,256})(?:/[^\s]*)?",
        value,
    )
    if not match:
        raise ValueError("invalid Google document link")
    return match[1]


def docs_url(document):
    return "https://docs.googleapis.com/v1/documents/" + document


def _extract_text(node, output):
    """Extract text runs from paragraphs, tables and nested document content."""
    if isinstance(node, list):
        for item in node:
            _extract_text(item, output)
    elif isinstance(node, dict):
        text_run = node.get("textRun")
        if isinstance(text_run, dict):
            value = text_run.get("content")
            if isinstance(value, str):
                output.append(value)
            return
        for key, value in node.items():
            if key not in ("textStyle", "paragraphStyle", "tableCellStyle"):
                _extract_text(value, output)


def fetch_document(session, url, view="PREVIEW_WITHOUT_SUGGESTIONS"):
    read = session.get(url, params={"suggestionsViewMode": view}, timeout=15)
    read.raise_for_status()
    doc = read.json()
    if not isinstance(doc, dict):
        raise ValueError("invalid Google document response")
    return doc


def read_mailbox(session, url, max_chars=MAX_DOCUMENT_CHARS):
    doc = fetch_document(session, url)
    revision = doc.get("revisionId")
    if not isinstance(revision, str) or not revision:
        raise RuntimeError("Google document revision is unavailable")
    output = []
    _extract_text(doc.get("body", {}).get("content", []), output)
    body = "".join(output)
    if len(body) > max_chars:
        raise RuntimeError("mailbox is too large; archive it and configure a fresh document")
    return revision, body


def read_document(session, url, max_chars=MAX_DOCUMENT_CHARS):
    """Backward-compatible tuple form used by existing campaign helpers."""
    return read_mailbox(session, url, max_chars)


def append_lines(session, url, revision, answers):
    if not revision:
        raise RuntimeError("Google document revision is unavailable")
    write = session.post(url + ":batchUpdate", timeout=15, json={
        "writeControl": {"requiredRevisionId": revision},
        "requests": [{"insertText": {"endOfSegmentLocation": {},
                                     "text": "\n" + "\n".join(answers) + "\n"}}],
    })
    write.raise_for_status()


def poll(session, url, gateway):
    revision, body = read_mailbox(session, url)
    answers = gateway.responses(body)
    if answers:
        append_lines(session, url, revision, answers)
    return len(answers)


def read_with_retry(session, url, attempts=4, deadline=None, sleep=time.sleep):
    """Retry safe reads only. An ambiguous write must be reconciled, not replayed."""
    try:
        from google.auth.exceptions import TransportError
    except ImportError:
        class TransportError(Exception):
            pass
    try:
        from requests.exceptions import (ConnectionError, HTTPError,
                                         SSLError, Timeout)
    except ImportError:
        class ConnectionError(OSError):
            pass
        class HTTPError(OSError):
            pass
        class SSLError(OSError):
            pass
        class Timeout(OSError):
            pass

    for attempt in range(attempts):
        try:
            return read_mailbox(session, url)
        except Exception as exc:
            if isinstance(exc, SSLError):
                raise
            if not isinstance(exc, (ConnectionError, Timeout, TransportError, HTTPError)):
                raise
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(exc, HTTPError) and status not in (429, 500, 502, 503, 504):
                raise
            delay = 2 ** (attempt + 1)
            if attempt + 1 == attempts or (
                deadline is not None and time.monotonic() + delay >= deadline
            ):
                raise
            sleep(delay)
    raise RuntimeError("Google Docs read failed")


def wait_response(session, url, rid, timeout=60, interval=2, sleep=time.sleep):
    prefix = "RESPONSE-" + rid + ": "
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, body = read_with_retry(session, url, deadline=deadline, sleep=sleep)
        hits = [line[len(prefix):] for line in body.splitlines() if line.startswith(prefix)]
        if len(hits) > 1:
            raise ValueError("response_conflict")
        if hits:
            import json
            return json.loads(hits[0])
        sleep(interval)
    raise TimeoutError("missing_response")


def serve(session, document, gateway, *, once=False, stop=None, reload=None,
          log=None, schedule=None, on_idle=None):
    """Poll a Docs mailbox until stopped or reloaded.

    ``on_idle`` runs only after a cycle that completed no requests. The caller
    owns the concrete maintenance action (for example safe archive rotation).
    """
    try:
        from requests import RequestException
    except ImportError:
        class RequestException(Exception):
            pass

    url = docs_url(document)
    try:
        return serve_loop(
            lambda: poll(session, url, gateway),
            once=once, stop=stop, reload=reload, log=log,
            schedule=schedule or PollSchedule(),
            stats={"read_calls": 1}, on_idle=on_idle,
        )
    except RequestException as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        hint = {
            400: "check the document revision and retry",
            401: "check the account credentials",
            403: "check editor access and the Google Docs API",
            404: "check the document ID and sharing",
            410: "the mailbox was removed; configure a fresh document",
        }.get(status, "check document access and configuration")
        raise RuntimeError("Google Docs connection failed; " + hint) from None
