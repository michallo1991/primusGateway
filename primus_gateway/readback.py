"""Private, verified Google Docs readbacks of authoritative large responses.

SQLite stays the operation journal. Short responses stay in the mailbox; large
or explicitly selected responses are mirrored to a private Docs document,
verified by reading it back, and only the document reference is cached in
SQLite. A response that cannot be read in a mailbox cell can therefore be
recovered locally without repeating the RPC.
"""
import json
import re

from .core import unique as default_unique
from .google_docs import document_id, docs_url, read_document

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DOCUMENT_URL = "https://docs.google.com/document/d/"

# Stay below Google's document character limit, including formatting.
MAX_CHARS = 850_000
# A legacy Sheets cell holds 12,000 ASCII characters. Responses above one
# cell are candidates for a Docs readback, even when their operation is not
# listed explicitly.
MIN_CHARS = 12_000
RETENTION_DAYS = 3
TAB = "Readbacks"
HEADER = ["ID", "Operation", "Chars", "Status", "Link"]


def payload(expected, max_chars=MAX_CHARS):
    text = json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True,
                      allow_nan=False)
    if len(text.encode("utf-16-le")) // 2 > max_chars:
        raise ValueError("readback_document_too_large")
    return text


def wanted(op, raw, *, ops=(), minimum=MIN_CHARS):
    return op in ops or len(raw) > minimum


def verify_body(body, rid, expected, *, unique=default_unique):
    header, _, raw = body.strip().partition("\n")
    if header != "PRIMUS READBACK | ID " + rid:
        raise ValueError("readback_id_mismatch")
    if json.loads(raw, object_pairs_hook=unique) != expected:
        raise ValueError("readback_payload_mismatch")


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS readback(
        channel TEXT NOT NULL, id TEXT NOT NULL, digest TEXT, op TEXT,
        document TEXT, status TEXT NOT NULL, chars INTEGER,
        created TEXT DEFAULT CURRENT_TIMESTAMP, updated TEXT,
        PRIMARY KEY(channel, id))""")


def _row(db, channel, rid):
    return db.execute(
        "SELECT digest,op,document,status,chars FROM readback WHERE channel=? AND id=?",
        (channel, rid),
    ).fetchone()


def _save(db, channel, rid, digest, op, document, status, chars):
    values = (digest, op, document, status, chars)
    with db:
        if _row(db, channel, rid):
            db.execute(
                """UPDATE readback SET digest=?,op=?,document=?,status=?,chars=?,
                updated=CURRENT_TIMESTAMP WHERE channel=? AND id=?""",
                (*values, channel, rid),
            )
        else:
            db.execute(
                """INSERT INTO readback(channel,id,digest,op,document,status,chars)
                VALUES(?,?,?,?,?,?,?)""",
                (channel, rid, *values),
            )


def _url(document):
    return DOCUMENT_URL + document + "/edit"


def _deleted(exc):
    return getattr(getattr(exc, "response", None), "status_code", None) == 404


def _create(session, rid):
    response = session.post(
        "https://docs.googleapis.com/v1/documents",
        json={"title": "Primus Gateway — Readback " + rid}, timeout=20,
    )
    response.raise_for_status()
    return document_id(response.json()["documentId"])


def _fill(session, document, rid, expected, text, *, unique=default_unique):
    """Append once, then verify. An ambiguous write is read, never replayed."""
    url = docs_url(document)
    limit = MAX_CHARS + 10_000
    revision, body = read_document(session, url, max_chars=limit)
    if body.strip():
        verify_body(body, rid, expected, unique=unique)
        return
    try:
        from .google_docs import append_lines
        append_lines(session, url, revision, ["PRIMUS READBACK | ID " + rid, text])
    except Exception:
        _, body = read_document(session, url, max_chars=limit)
        verify_body(body, rid, expected, unique=unique)
    else:
        _, body = read_document(session, url, max_chars=limit)
        verify_body(body, rid, expected, unique=unique)


def ensure(db, channel, session, rid, expected, *, digest=None, op=None,
           verify=False, replace=False, max_chars=MAX_CHARS, unique=default_unique):
    """Return a verified Docs link for one authoritative response.

    A ready row is reused without a network read unless verify/rebuild is
    requested. The readback table caches only the reference, never a second
    copy of the response payload.
    """
    if not ID.fullmatch(rid):
        raise ValueError("invalid_readback_id")
    text = payload(expected, max_chars)
    setup(db)
    saved = _row(db, channel, rid)
    if saved and saved[0] and digest and saved[0] != digest:
        raise ValueError("readback_journal_mismatch")
    document = saved[2] if saved else None
    status = saved[3] if saved else None
    if document and status == "ready" and not (verify or replace):
        return _url(document)
    if document and status in ("ready", "pending"):
        try:
            _fill(session, document, rid, expected, text, unique=unique)
        except ValueError:
            if not (verify or replace):
                raise
        except Exception as exc:
            if not _deleted(exc):
                raise
        else:
            _save(db, channel, rid, digest, op, document, "ready", len(text))
            return _url(document)
    # Record the created ID before inserting text, so a retry verifies the
    # same document instead of creating a second one or appending twice.
    document = _create(session, rid)
    _save(db, channel, rid, digest, op, document, "pending", len(text))
    _fill(session, document, rid, expected, text, unique=unique)
    _save(db, channel, rid, digest, op, document, "ready", len(text))
    return _url(document)


def _columns(db):
    return {row[1] for row in db.execute("PRAGMA table_info(rpc)")}


def pending(db, channel, *, limit=2, minimum=MIN_CHARS, days=RETENTION_DAYS, ops=()):
    """Oldest eligible responses that still need a verified readback."""
    setup(db)
    columns = _columns(db)
    op_expr = "r.op" if "op" in columns else "NULL"
    conditions = ["r.channel=?", "r.response IS NOT NULL"]
    parameters = [channel]
    if ops:
        marks = ",".join("?" for _ in ops)
        conditions.append("(%s IN (%s) OR length(r.response)>?)" % (op_expr, marks))
        parameters.extend(ops)
        parameters.append(minimum)
    else:
        conditions.append("length(r.response)>?")
        parameters.append(minimum)
    order = "r.rowid ASC"
    if "created" in columns and days is not None:
        conditions.append("r.created>=datetime('now',?)")
        parameters.append("-%d days" % int(days))
        order = "r.created ASC,r.rowid ASC"
    sql = """SELECT r.id,%s,r.digest,r.response FROM rpc r
        LEFT JOIN readback b ON b.channel=r.channel AND b.id=r.id
        WHERE %s AND (b.id IS NULL OR b.status!='ready')
        ORDER BY %s LIMIT ?""" % (op_expr, " AND ".join(conditions), order)
    parameters.append(limit)
    return db.execute(sql, parameters).fetchall()


def history(db, channel, *, limit=20, minimum=MIN_CHARS, ops=()):
    """Read-only diagnostics; does not create or migrate any table."""
    columns = _columns(db)
    op_expr = "r.op" if "op" in columns else "NULL"
    created_expr = "r.created" if "created" in columns else "NULL"
    conditions = ["r.channel=?", "r.response IS NOT NULL"]
    parameters = [channel]
    if ops:
        marks = ",".join("?" for _ in ops)
        conditions.append("(%s IN (%s) OR length(r.response)>?)" % (op_expr, marks))
        parameters.extend(ops)
        parameters.append(minimum)
    else:
        conditions.append("length(r.response)>?")
        parameters.append(minimum)
    order = "r.created DESC,r.rowid DESC" if "created" in columns else "r.rowid DESC"
    select = "r.id,%s,length(r.response),%s" % (op_expr, created_expr)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='readback'").fetchone():
        sql = """SELECT %s,b.status,b.document FROM rpc r
            LEFT JOIN readback b ON b.channel=r.channel AND b.id=r.id
            WHERE %s ORDER BY %s LIMIT ?""" % (select, " AND ".join(conditions), order)
    else:
        sql = """SELECT %s,NULL,NULL FROM rpc r
            WHERE %s ORDER BY %s LIMIT ?""" % (select, " AND ".join(conditions), order)
    parameters.append(limit)
    return db.execute(sql, parameters).fetchall()


def _titles(session, sheet_id):
    response = session.get(
        "https://sheets.googleapis.com/v4/spreadsheets/" + sheet_id,
        params={"fields": "sheets.properties.title"}, timeout=15,
    )
    response.raise_for_status()
    return [item.get("properties", {}).get("title")
            for item in response.json().get("sheets", [])]


def _ensure_tab(session, sheet_id):
    if TAB in _titles(session, sheet_id):
        return
    base = "https://sheets.googleapis.com/v4/spreadsheets/" + sheet_id
    try:
        response = session.post(base + ":batchUpdate", timeout=15, json={"requests": [
            {"addSheet": {"properties": {"title": TAB,
                                         "gridProperties": {"frozenRowCount": 1}}}}]})
        response.raise_for_status()
    except Exception:
        if TAB not in _titles(session, sheet_id):
            raise
    response = session.put(
        base + "/values/" + TAB + "!A1:E",
        params={"valueInputOption": "RAW"}, json={"values": [HEADER]}, timeout=15,
    )
    response.raise_for_status()


def publish(session, sheet_id, rid, op, chars, url):
    """Best-effort discovery row so a client can find a large response."""
    _ensure_tab(session, sheet_id)
    base = ("https://sheets.googleapis.com/v4/spreadsheets/" + sheet_id +
            "/values/" + TAB + "!A1:E")
    existing = session.get(base, timeout=15)
    existing.raise_for_status()
    rows = existing.json().get("values", [])
    if any(len(row) >= len(HEADER) and row[0] == rid and row[4] == url for row in rows):
        return
    response = session.post(
        base + ":append",
        params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
        json={"values": [[rid, op or "?", chars, "READY", url]]}, timeout=15,
    )
    response.raise_for_status()


class Worker:
    """Generate missing readbacks after a successful mailbox poll.

    Failures never break the mailbox worker and are retried manually from a
    panel. The in-memory set only prevents a persistent cloud error from
    consuming every poll cycle in the same worker process.
    """

    def __init__(self, db, channel, session, report=None, *, sheet_id=None,
                 limit=2, minimum=MIN_CHARS, days=RETENTION_DAYS, ops=(),
                 max_chars=MAX_CHARS, unique=default_unique):
        self.db = db
        self.channel = channel
        self.session = session
        self.report = report
        self.sheet_id = sheet_id
        self.limit = limit
        self.minimum = minimum
        self.days = days
        self.ops = ops
        self.max_chars = max_chars
        self.unique = unique
        self.failed = set()

    def flush(self, *_ignored):
        for rid, op, digest, response in pending(
                self.db, self.channel, limit=self.limit + len(self.failed),
                minimum=self.minimum, days=self.days, ops=self.ops):
            if rid in self.failed:
                continue
            try:
                expected = json.loads(response, object_pairs_hook=self.unique)
                url = ensure(
                    self.db, self.channel, self.session, rid, expected,
                    digest=digest, op=op, max_chars=self.max_chars,
                    unique=self.unique,
                )
            except Exception as exc:
                self.failed.add(rid)
                if self.report:
                    self.report("READBACK | %s | error: %s" % (rid, type(exc).__name__))
                continue
            if self.report:
                self.report("READBACK | %s | %s | %d chars | %s"
                            % (rid, op or "?", len(response), url))
            if self.sheet_id:
                try:
                    publish(self.session, self.sheet_id, rid, op, len(response), url)
                except Exception as exc:
                    if self.report:
                        self.report("READBACK | %s | sheet link: %s"
                                    % (rid, type(exc).__name__))
        return len(self.failed)


def rebuild(db, channel, session, rid, *, sheet_id=None, max_chars=MAX_CHARS,
            unique=default_unique):
    """Verify and, when needed, recreate one readback from the local journal."""
    if not ID.fullmatch(rid):
        raise ValueError("invalid_readback_id")
    columns = _columns(db)
    op_expr = "op" if "op" in columns else "NULL"
    row = db.execute(
        "SELECT digest,%s,response FROM rpc WHERE channel=? AND id=?" % op_expr,
        (channel, rid),
    ).fetchone()
    if row is None or row[2] is None:
        raise ValueError("unknown_response")
    url = ensure(db, channel, session, rid, json.loads(row[2], object_pairs_hook=unique),
                 digest=row[0], op=row[1], verify=True, replace=True,
                 max_chars=max_chars, unique=unique)
    if sheet_id:
        try:
            publish(session, sheet_id, rid, row[1], len(row[2]), url)
        except Exception:
            pass  # The local link is still valid and returned to the caller.
    return url
