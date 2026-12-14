import hashlib
import json
import sqlite3
import unittest

from primus_gateway import archive
from primus_gateway.core import encode


def paragraph(text, start, *, suggestion=False):
    value = {"textRun": {"content": text}}
    if suggestion:
        value["textRun"]["suggestedInsertionIds"] = ["suggest-1"]
    return {"paragraph": {"elements": [value]},
            "startIndex": start, "endIndex": start + len(text.encode("utf-16-le")) // 2}


def document(pairs, *, suggestion=False, note="note\n", response_encoder=encode,
             response_value=None):
    content = []
    position = 1
    for index in range(pairs):
        request = "REQUEST-r%d: %s\n" % (index, encode({"op": "ping"}))
        value = {"result": {"n": index}} if response_value is None else response_value
        response = "RESPONSE-r%d: %s\n" % (index, response_encoder(value))
        block = paragraph(request, position, suggestion=suggestion and index == 0)
        content.append(block)
        position = block["endIndex"]
        block = paragraph(response, position)
        content.append(block)
        position = block["endIndex"]
    content.append(paragraph(note, position))
    return {"revisionId": "rev-1", "body": {"content": content}}


def journal(pairs, *, digest=None, response_encode=encode, response_value=None):
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE rpc(channel TEXT, id TEXT, digest TEXT, response TEXT,
                                  PRIMARY KEY(channel,id))""")
    for index in range(pairs):
        request = encode({"op": "ping"})
        check = digest or hashlib.sha256(request.encode("utf-8")).hexdigest()
        value = {"result": {"n": index}} if response_value is None else response_value
        db.execute("INSERT INTO rpc VALUES(?,?,?,?)",
                   ("ch", "r%d" % index, check, response_encode(value)))
    return db


class Response:
    def raise_for_status(self):
        pass


class Session:
    def __init__(self, doc):
        self.doc = doc
        self.payloads = []

    def get(self, url, **kwargs):
        return self

    def raise_for_status(self):
        pass

    def json(self):
        return self.doc

    def post(self, url, **kwargs):
        self.payloads.append(kwargs["json"])
        return Response()


class ArchiveTest(unittest.TestCase):
    def test_plan_keeps_newest_pairs_and_ignores_notes(self):
        db = journal(6)
        pairs = archive.plan(document(6), db, "ch", threshold=1, keep=1)
        self.assertEqual([rid for rid, _ in pairs], ["r0", "r1", "r2", "r3", "r4"])

    def test_suggestion_blocks_every_pair(self):
        db = journal(3)
        self.assertEqual(archive.plan(document(3, suggestion=True), db, "ch",
                                      threshold=1, keep=1), [])

    def test_digest_must_match(self):
        db = journal(1)
        db.execute("UPDATE rpc SET digest='bad'")
        self.assertEqual(archive.plan(document(1), db, "ch", threshold=1, keep=0), [])

    def test_non_ascii_journal_uses_its_encoder(self):
        unicode_encode = lambda value: json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        value = {"result": {"n": "zażółć"}}
        db = journal(1, response_encode=unicode_encode, response_value=value)
        doc = document(1, response_encoder=unicode_encode, response_value=value)
        self.assertEqual([], archive.plan(doc, db, "ch", threshold=1, keep=0))
        self.assertEqual(["r0"], [rid for rid, _ in archive.plan(
            doc, db, "ch", threshold=1, keep=0, encode=unicode_encode)])

    def test_compact_copies_then_deletes_descending(self):
        db = journal(6)
        doc = document(6)
        session = Session(doc)
        count = archive.compact(session, "test", db, "ch", threshold=1, keep=1)
        self.assertEqual(count, 5)
        self.assertEqual(5, db.execute("SELECT COUNT(*) FROM archive").fetchone()[0])
        ranges = session.payloads[0]["requests"]
        starts = [item["deleteContentRange"]["range"]["startIndex"] for item in ranges]
        self.assertEqual(starts, sorted(starts, reverse=True))
        self.assertEqual(session.payloads[0]["writeControl"],
                         {"requiredRevisionId": "rev-1"})


if __name__ == "__main__":
    unittest.main()
