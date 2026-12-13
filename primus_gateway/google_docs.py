"""Google Docs mailbox transport; no dependence on any particular plugin."""
import re
import time

DOC_ID = re.compile(r"[A-Za-z0-9_-]+")


def document_id(value):
    if DOC_ID.fullmatch(value):
        return value
    match = re.fullmatch(r"https://docs\.google\.com/document/(?:u/\d+/)?d/([A-Za-z0-9_-]+)(?:/[^\s]*)?", value)
    if not match:
        raise ValueError("invalid Google document link")
    return match[1]


def poll(session, url, gateway):
    read = session.get(url, params={"suggestionsViewMode": "PREVIEW_WITHOUT_SUGGESTIONS"}, timeout=15)
    read.raise_for_status()
    doc = read.json()
    revision = doc.get("revisionId")
    if not revision:
        raise RuntimeError("document editor access required")
    body = "\n".join("".join(element.get("textRun", {}).get("content", "\ufffc")
                               for element in block["paragraph"]["elements"])
                     for block in doc["body"]["content"] if "paragraph" in block)
    answers = gateway.responses(body)
    if answers:
        write = session.post(url + ":batchUpdate", timeout=15, json={
            "writeControl": {"requiredRevisionId": revision},
            "requests": [{"insertText": {"endOfSegmentLocation": {},
                                         "text": "\n" + "\n".join(answers) + "\n"}}],
        })
        write.raise_for_status()
    return len(answers)


def serve(session, document, gateway, *, once=False):
    from requests import RequestException
    url = "https://docs.googleapis.com/v1/documents/" + document
    delay = 3
    while True:
        try:
            poll(session, url, gateway)
            delay = 3
        except RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if once or status in (401, 403, 404):
                raise RuntimeError("Google Docs connection failed") from None
            # Re-read after any ambiguous write or revision conflict; journal
            # prevents duplicate execution.
            delay = min(delay * 2, 60)
        if once:
            return
        time.sleep(delay)
