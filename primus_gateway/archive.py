"""Safe archive of exact old RPC pairs from a Google Docs or Sheets mailbox.

The local SQLite journal remains authoritative. Only a REQUEST/RESPONSE pair
whose request digest and stored response match the journal is eligible. Any
suggestion, ambiguous row, pending request or unparsable note blocks rotation.
Archived pairs are copied to the ``archive`` table before their paragraphs are
removed in one revision-controlled batch update.
"""
from collections import defaultdict
import hashlib
import json
import re
import time

from .core import encode as default_encode
from .core import unique as default_unique
from .google_sheets import (
    REQUEST_HEADER, RESPONSE_HEADER, canonical, digest, requests_from, responses_from,
)

MAX_UNITS = 350_000
KEEP = 3
LIMIT = 32

# Sheets thresholds cover both mailbox tabs together.
SHEETS_MAX_CHARS = 60_000
SHEETS_MAX_ROWS = 200
SHEETS_KEEP = 10
SHEETS_LIMIT = 200
SHEETS_INTERVAL = 60

LINE = re.compile(r"^(REQUEST|RESPONSE)-([a-zA-Z0-9_-]{1,64}):[ \t]*(.*)\n\Z")


def _saved(db, channel, rid):
    return db.execute(
        "SELECT digest,response FROM rpc WHERE channel=? AND id=?", (channel, rid)
    ).fetchone()


def plan(doc, db, channel, *, encode=default_encode, unique=default_unique,
         threshold=MAX_UNITS, keep=KEEP, limit=LIMIT):
    """Return the oldest exact pairs that are safe to remove.

    ``encode`` and ``unique`` must match the journal's canonical response
    encoding. For the campaign journal pass its own helpers; otherwise a
    non-ASCII response would not compare byte-for-byte.
    """
    blocks = doc.get("body", {}).get("content", [])
    if not blocks or blocks[-1].get("endIndex", 0) <= threshold or not doc.get("revisionId"):
        return []
    by_id = defaultdict(list)
    for block in blocks:
        paragraph = block.get("paragraph", {})
        elements = paragraph.get("elements", [])
        if any("suggestedInsertionIds" in el.get("textRun", {}) or
               "suggestedDeletionIds" in el.get("textRun", {}) for el in elements):
            return []
        text = "".join(el.get("textRun", {}).get("content", "\ufffc") for el in elements)
        match = LINE.match(text)
        if not match:
            continue
        start, end = block.get("startIndex", 0), block.get("endIndex", 0)
        safe = (start >= 1 and end < blocks[-1]["endIndex"]
                and end - start == len(text.encode("utf-16-le")) // 2
                and all("textRun" in el and not any(k.startswith("suggested") for k in el["textRun"])
                        for el in elements))
        by_id[match[2]].append((match[1], start, end, text, match[3], safe))
    pairs = []
    for rid, rows in by_id.items():
        if (len(rows) != 2 or [row[0] for row in rows] != ["REQUEST", "RESPONSE"]
                or not all(row[5] for row in rows)):
            continue
        saved = _saved(db, channel, rid)
        if not saved or saved[1] is None:
            continue
        raw_request = rows[0][4]
        try:
            request = json.loads(raw_request, object_pairs_hook=unique)
            response = json.loads(rows[1][4], object_pairs_hook=unique)
        except (ValueError, RecursionError):
            continue
        # The standalone journal hashes the raw mailbox text; the campaign
        # journal hashes its canonical request. Accept either exact match.
        request_hashes = {
            hashlib.sha256(raw_request.encode("utf-8")).hexdigest(),
            hashlib.sha256(encode(request).encode("utf-8")).hexdigest(),
        }
        if saved[0] not in request_hashes:
            continue
        if encode(response) != saved[1]:
            continue
        pairs.append((rid, rows))
    ordered = sorted(pairs, key=lambda pair: pair[1][1][1])
    if keep:
        ordered = ordered[:-keep]
    return ordered[:limit]


def _table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS archive (
        channel TEXT, id TEXT, revision TEXT, request TEXT, response TEXT,
        archived TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(channel,id,revision))""")


def compact(session, url, db, channel, *, view="SUGGESTIONS_INLINE",
            encode=default_encode, unique=default_unique, threshold=MAX_UNITS,
            keep=KEEP, limit=LIMIT):
    """Archive and remove eligible pairs. Returns the number of pairs removed."""
    from .google_docs import fetch_document

    doc = fetch_document(session, url, view)
    pairs = plan(doc, db, channel, encode=encode, unique=unique,
                 threshold=threshold, keep=keep, limit=limit)
    if not pairs:
        return 0
    revision = doc["revisionId"]
    with db:
        _table(db)
        db.executemany(
            "INSERT OR IGNORE INTO archive(channel,id,revision,request,response) VALUES(?,?,?,?,?)",
            [(channel, rid, revision, rows[0][3], rows[1][3]) for rid, rows in pairs],
        )
    spans = sorted(((row[1], row[2]) for _, rows in pairs for row in rows), reverse=True)
    response = session.post(url + ":batchUpdate", timeout=20, json={
        "writeControl": {"requiredRevisionId": revision},
        "requests": [{"deleteContentRange": {
            "range": {"startIndex": start, "endIndex": end}}} for start, end in spans],
    })
    response.raise_for_status()
    return len(pairs)


def plan_sheets(request_values, response_values, db, channel, *,
                max_chars=SHEETS_MAX_CHARS, max_rows=SHEETS_MAX_ROWS,
                keep=SHEETS_KEEP, limit=SHEETS_LIMIT):
    """Return the oldest answered Sheets pairs that are safe to remove.

    Each entry is ``(id, raw, result, request_indexes, response_indexes)`` with
    zero-based sheet row indexes. A pair is eligible only when the journal holds
    a completed receipt for the same request, so appending its ID again replays
    the receipt instead of running the tool. Pending, quarantined and unjournaled
    rows stay in the sheet. A damaged mailbox blocks the whole rotation.
    """
    if keep < 1:  # Sheets rejects deleting every non-frozen row.
        raise ValueError("keep must be at least 1")
    if (not request_values or request_values[0] != REQUEST_HEADER
            or not response_values or response_values[0] != RESPONSE_HEADER):
        return []
    used = [row for values in (request_values, response_values) for row in values[1:]
            if any(cell != "" for cell in row)]
    if len(used) <= max_rows and sum(len(str(cell)) for row in used for cell in row) <= max_chars:
        return []
    try:
        requests = requests_from(request_values, {})
        responses = responses_from(response_values)
    except (ValueError, RecursionError):
        return []
    positions = []
    for values in (request_values, response_values):
        by_id = defaultdict(list)
        for index, row in enumerate(values[1:], 1):
            if row and isinstance(row[0], str):
                by_id[row[0]].append(index)
        positions.append(by_id)
    request_rows, response_rows = positions
    pairs = []
    # Response order is completion order, so the oldest answers come first.
    for rid in sorted(responses, key=lambda item: response_rows[item][0]):
        request_hash, result = responses[rid]
        raw = requests.get(rid)
        if raw is None or digest(raw) != request_hash:
            continue
        saved = _saved(db, channel, rid)
        if not saved or saved[0] != request_hash or saved[1] is None:
            continue
        pairs.append((rid, raw, result, request_rows[rid], response_rows[rid]))
    return pairs[:-keep][:limit]


def _deletions(sheet_id, indexes):
    """Bottom-up ``deleteDimension`` requests, one per contiguous run of rows."""
    runs = []
    for index in sorted(indexes):
        if runs and runs[-1][1] == index:
            runs[-1][1] = index + 1
        else:
            runs.append([index, index + 1])
    return [{"deleteDimension": {"range": {
        "sheetId": sheet_id, "dimension": "ROWS", "startIndex": start, "endIndex": end}}}
        for start, end in reversed(runs)]


def compact_sheets(transport, db, channel, **limits):
    """Archive and remove eligible Sheets pairs. Returns the number of pairs removed.

    Sheets has no revision precondition. Appends during the rotation are safe
    because they land below the deleted rows; sorting or deleting mailbox rows
    by hand while the worker runs is not.
    """
    request_values, response_values = transport._read_ranges("Requests!A1:D", "Responses!A1:G")
    pairs = plan_sheets(request_values, response_values, db, channel, **limits)
    if not pairs:
        return 0
    response = transport.session.get(
        transport.url, params={"fields": "sheets.properties(sheetId,title)"}, timeout=30)
    response.raise_for_status()
    sheets = {item["properties"]["title"]: item["properties"]["sheetId"]
              for item in response.json().get("sheets", [])}
    if "Requests" not in sheets or "Responses" not in sheets:
        raise ValueError("mailbox sheets missing")
    with db:
        _table(db)
        db.executemany(
            "INSERT OR IGNORE INTO archive(channel,id,revision,request,response) VALUES(?,?,?,?,?)",
            [(channel, rid, digest(canonical(result)), raw, canonical(result))
             for rid, raw, result, _, _ in pairs],
        )
    requests = (_deletions(sheets["Requests"], [i for pair in pairs for i in pair[3]])
                + _deletions(sheets["Responses"], [i for pair in pairs for i in pair[4]]))
    # Even an ambiguous failure may have moved rows: always re-read in full.
    transport.invalidate()
    response = transport.session.post(
        transport.url + ":batchUpdate", timeout=30, json={"requests": requests})
    response.raise_for_status()
    return len(pairs)


def sheets_archiver(transport, db, channel, *, report=None, interval=SHEETS_INTERVAL,
                    clock=time.monotonic):
    """Return an idle callback that rotates at most once per ``interval`` seconds."""
    last = None

    def run():
        nonlocal last
        now = clock()
        if last is not None and now - last < interval:
            return 0
        last = now
        count = compact_sheets(transport, db, channel)
        if count and report:
            report("ARCHIVE | sheets | pairs=%d" % count)
        return count

    return run
