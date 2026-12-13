"""Google Docs mailbox transport; independent of any particular plugin."""
import re
import time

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


def read_mailbox(session, url):
    read = session.get(
        url, params={"suggestionsViewMode": "PREVIEW_WITHOUT_SUGGESTIONS"},
        timeout=15,
    )
    read.raise_for_status()
    doc = read.json()
    revision = doc.get("revisionId")
    if not isinstance(revision, str) or not revision:
        raise RuntimeError("Google document revision is unavailable")
    output = []
    _extract_text(doc.get("body", {}).get("content", []), output)
    body = "".join(output)
    if len(body) > MAX_DOCUMENT_CHARS:
        raise RuntimeError("mailbox is too large; archive it and configure a fresh document")
    return revision, body


def poll(session, url, gateway):
    revision, body = read_mailbox(session, url)
    answers = gateway.responses(body)
    if answers:
        write = session.post(url + ":batchUpdate", timeout=15, json={
            "writeControl": {"requiredRevisionId": revision},
            "requests": [{"insertText": {"endOfSegmentLocation": {},
                                         "text": "\n" + "\n".join(answers) + "\n"}}],
        })
        write.raise_for_status()
    return len(answers)


def serve(session, document, gateway, *, once=False, stop=None):
    from requests import RequestException
    url = "https://docs.googleapis.com/v1/documents/" + document
    delay = 3
    while stop is None or not stop():
        try:
            poll(session, url, gateway)
            delay = 3
        except RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if once or status in (400, 401, 403, 404, 410):
                raise RuntimeError("Google Docs connection failed; check document access and configuration") from None
            if status is not None and status < 500 and status != 409 and status != 429:
                raise RuntimeError("Google Docs rejected the mailbox request") from None
            # Re-read after ambiguous writes, rate limits and revision conflicts.
            # The durable journal prevents repeating a completed operation.
            delay = min(delay * 2, 60)
        if once:
            return
        for _ in range(delay):
            if stop is not None and stop():
                return
            time.sleep(1)
