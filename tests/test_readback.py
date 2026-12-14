import json
import sqlite3
import unittest

from primus_gateway import readback
from primus_gateway.core import encode


class Response:
    def __init__(self, payload=None, status=200):
        self.payload = payload or {}
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP %d" % self.status_code)

    def json(self):
        return self.payload


class Session:
    def __init__(self):
        self.documents = {}
        self.calls = []
        self.next_id = 0

    def _key(self, url):
        return url.rsplit("/", 1)[-1].split(":")[0]

    def get(self, url, **kwargs):
        self.calls.append(("get", url))
        document = self.documents[self._key(url)]
        body = {"content": [{"paragraph": {"elements": [
            {"textRun": {"content": document["body"]}}]}}]}
        return Response({"revisionId": str(document["revision"]), "body": body})

    def post(self, url, **kwargs):
        self.calls.append(("post", url))
        if url == "https://docs.googleapis.com/v1/documents":
            self.next_id += 1
            document = "doc%d" % self.next_id
            self.documents[document] = {"body": "", "revision": 0}
            return Response({"documentId": document})
        if url.endswith(":batchUpdate"):
            key = self._key(url)
            text = kwargs["json"]["requests"][0]["insertText"]["text"]
            self.documents[key]["body"] += text
            self.documents[key]["revision"] += 1
            return Response()
        raise AssertionError("unexpected post " + url)


def database(*, with_op=True):
    db = sqlite3.connect(":memory:")
    if with_op:
        db.execute("""CREATE TABLE rpc(channel TEXT, id TEXT, digest TEXT, response TEXT,
                     op TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(channel,id))""")
    else:
        db.execute("""CREATE TABLE rpc(channel TEXT, id TEXT, digest TEXT, response TEXT,
                     PRIMARY KEY(channel,id))""")
    return db


def insert(db, rid, expected, *, op=None, digest="digest"):
    columns = "channel,id,digest,response"
    values = ["ch", rid, digest, encode(expected)]
    if op is not None:
        columns += ",op"
        values.append(op)
    db.execute("INSERT INTO rpc(%s) VALUES(%s)" % (
        columns, ",".join("?" for _ in values)), values)


class ReadbackTest(unittest.TestCase):
    def test_wanted_payload(self):
        self.assertTrue(readback.wanted("campaign.bootstrap", "{}",
                                        ops=("campaign.bootstrap",)))
        self.assertFalse(readback.wanted("ping", "{}", minimum=12_000))
        with self.assertRaisesRegex(ValueError, "readback_document_too_large"):
            readback.payload({"x": "y"}, max_chars=1)

    def test_ensure_is_cached_and_verified(self):
        db = database()
        session = Session()
        expected = {"result": {"text": "duża odpowiedź"}}
        url = readback.ensure(db, "ch", session, "r1", expected,
                              digest="digest", op="test")
        self.assertTrue(url.endswith("/edit"))
        self.assertEqual(1, len(session.documents))
        self.assertEqual("ready", db.execute(
            "SELECT status FROM readback WHERE id='r1'").fetchone()[0])
        before = len(session.calls)
        self.assertEqual(url, readback.ensure(db, "ch", session, "r1", expected,
                                              digest="digest", op="test"))
        self.assertEqual(before, len(session.calls))

    def test_digest_mismatch_fails_before_network(self):
        db = database()
        readback.setup(db)
        db.execute("""INSERT INTO readback(channel,id,digest,op,document,status,chars)
                      VALUES('ch','r1','actual','op','doc0','ready',1)""")
        session = Session()
        with self.assertRaisesRegex(ValueError, "readback_journal_mismatch"):
            readback.ensure(db, "ch", session, "r1", {"result": {}},
                            digest="other")
        self.assertEqual([], session.calls)

    def test_pending_history_and_worker_without_op_column(self):
        db = database(with_op=False)
        expected = {"result": {"text": "x" * 20}}
        insert(db, "r1", expected)
        self.assertEqual(["r1"], [row[0] for row in readback.pending(
            db, "ch", minimum=10)])
        session = Session()
        reports = []
        worker = readback.Worker(db, "ch", session, reports.append, minimum=10)
        self.assertEqual(0, worker.flush())
        self.assertIn("READBACK | r1", reports[0])
        self.assertEqual([], readback.pending(db, "ch", minimum=10))
        self.assertEqual("ready", readback.history(
            db, "ch", minimum=10)[0][4])

    def test_worker_publishes_optional_sheet_link(self):
        db = database()
        insert(db, "r1", {"result": {"text": "x" * 20}}, op="test")
        session = Session()
        published = []
        original = readback.publish
        readback.publish = lambda *args: published.append(args[1])
        try:
            worker = readback.Worker(db, "ch", session, sheet_id="sheet",
                                     minimum=10)
            self.assertEqual(0, worker.flush())
        finally:
            readback.publish = original
        self.assertEqual(["sheet"], published)


if __name__ == "__main__":
    unittest.main()
