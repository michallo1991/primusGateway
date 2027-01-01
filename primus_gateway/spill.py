"""Spill large Google Sheets responses into one lightweight Drive file.

A Responses cell is a poor carrier for large text: Drive previews trim long
cells and a multi-page result costs an extra ``response.page`` round for every
page. Instead, a response above the configured threshold is written once as a
private JSON file in the user's Drive and the Responses row carries only a
small pointer (file link, byte count and SHA256). The full RPC response stays
authoritative in the local journal and the file link is cached there, so a
retry never uploads the same response twice.
"""
import hashlib
from uuid import uuid4

from .core import wire_encode

UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
VIEW_URL = "https://drive.google.com/file/d/%s/view"
MIME = "application/json"
DEFAULT_THRESHOLD = 1_500
MAX_SPILL_BYTES = 4_000_000


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS spill(
        channel TEXT NOT NULL, id TEXT NOT NULL, digest TEXT NOT NULL,
        file_id TEXT NOT NULL, url TEXT NOT NULL, bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(channel, id))""")


def payload(response):
    """The exact JSON bytes a model reads from the spilled file."""
    return wire_encode(response).encode("utf-8")


def _row(db, channel, rid):
    return db.execute(
        "SELECT digest,file_id,url,bytes,sha256 FROM spill WHERE channel=? AND id=?",
        (channel, rid),
    ).fetchone()


def _save(db, channel, rid, digest, file_id, url, size, checksum):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO spill(channel,id,digest,file_id,url,bytes,sha256) "
            "VALUES(?,?,?,?,?,?,?)",
            (channel, rid, digest, file_id, url, size, checksum),
        )


def envelope(rid, file_id, url, size, checksum):
    return {"result": {"spilled": {
        "request_id": rid,
        "file_id": file_id,
        "url": url,
        "bytes": size,
        "sha256": checksum,
        "format": MIME,
        "hint": "Read Drive file for full JSON response.",
    }}}


def upload(session, rid, data, *, folder=None, timeout=30):
    """Upload one private JSON file and return ``(file_id, view_url)``."""
    boundary = "primus-" + uuid4().hex
    metadata = {"name": "primus-%s.json" % rid, "mimeType": MIME}
    if folder:
        metadata["parents"] = [folder]
    meta = wire_encode(metadata).encode("utf-8")
    body = (
        ("--" + boundary + "\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n").encode("ascii")
        + meta
        + ("\r\n--" + boundary + "\r\nContent-Type: " + MIME + "\r\n\r\n").encode("ascii")
        + data
        + ("\r\n--" + boundary + "--\r\n").encode("ascii")
    )
    response = session.post(
        UPLOAD_URL,
        params={"uploadType": "multipart", "fields": "id,webViewLink"},
        headers={"Content-Type": "multipart/related; boundary=" + boundary},
        data=body, timeout=timeout,
    )
    response.raise_for_status()
    info = response.json()
    if not isinstance(info, dict):
        raise ValueError("invalid Drive upload response")
    file_id = info.get("id")
    if not isinstance(file_id, str) or not 1 <= len(file_id) <= 256:
        raise ValueError("missing Drive file id")
    url = info.get("webViewLink")
    if not isinstance(url, str) or not url.startswith("https://"):
        url = VIEW_URL % file_id
    return file_id, url


def spill_answer(db, channel, session, rid, raw, response, *, threshold, folder=None,
                 report=None):
    """Replace a large successful result with a small Drive pointer envelope.

    Upload failures propagate to the caller, which falls back to normal
    Responses rows so the mailbox stays usable even without Drive permissions.
    """
    if threshold <= 0 or not isinstance(response, dict) or "result" not in response:
        return response
    data = payload(response)
    size = len(data)
    if size <= threshold or size > MAX_SPILL_BYTES:
        return response
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    checksum = hashlib.sha256(data).hexdigest()
    setup(db)
    saved = _row(db, channel, rid)
    if saved and saved[0] == digest:
        return envelope(rid, saved[1], saved[2], saved[3], saved[4])
    file_id, url = upload(session, rid, data, folder=folder)
    _save(db, channel, rid, digest, file_id, url, size, checksum)
    if report:
        report("Sheets | %s | spilled | bytes=%d | %s" % (rid, size, url))
    return envelope(rid, file_id, url, size, checksum)
