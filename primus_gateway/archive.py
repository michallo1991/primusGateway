"""Safe archive of exact old RPC pairs from a Google Docs mailbox.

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

from .core import encode as default_encode
from .core import unique as default_unique

MAX_UNITS = 350_000
KEEP = 3
LIMIT = 32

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
        db.execute("""CREATE TABLE IF NOT EXISTS archive (
            channel TEXT, id TEXT, revision TEXT, request TEXT, response TEXT,
            archived TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(channel,id,revision))""")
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
