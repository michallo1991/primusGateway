import json
import tempfile
import unittest
from pathlib import Path

from primus_gateway.archive import compact_sheets, sheets_archiver
from primus_gateway.core import Gateway, Registry
from primus_gateway.google_sheets import SheetsTransport

try:
    from tests.test_google_sheets import FakeSession, Reply
except ImportError:  # ``unittest discover -s tests``
    from test_google_sheets import FakeSession, Reply

SHEET_IDS = {11: "requests", 22: "responses"}


class RotatingSession(FakeSession):
    """FakeSession with sheet metadata and atomic row deletion."""

    def __init__(self):
        super().__init__()
        self.batches = []
        self.batch_failure = None

    def get(self, url, **kwargs):
        if "values:batchGet" not in url:
            return Reply({"sheets": [
                {"properties": {"sheetId": 11, "title": "Requests"}},
                {"properties": {"sheetId": 22, "title": "Responses"}}]})
        return super().get(url, **kwargs)

    def post(self, url, **kwargs):
        if not url.endswith(":batchUpdate"):
            return super().post(url, **kwargs)
        self.batches.append(kwargs["json"]["requests"])
        for item in self.batches[-1]:
            span = item["deleteDimension"]["range"]
            rows = getattr(self, SHEET_IDS[span["sheetId"]])
            del rows[span["startIndex"]:span["endIndex"]]
        return Reply(error=self.batch_failure)


class SheetsArchiveTest(unittest.TestCase):
    def setUp(self):
        self.session = RotatingSession()
        self.transport = SheetsTransport(self.session, "abc")
        self.calls = []
        registry = Registry()
        registry.add("demo.echo", lambda a: self.calls.append(a) or a,
                     "echo", {}, enabled=True, read_only=True)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.gateway = Gateway(registry, Path(temp.name) / "rpc.db", "sheets:abc")
        self.addCleanup(self.gateway.close)

    def request(self, rid, n=0):
        return [rid, "tools.call",
                json.dumps({"tool": "demo.echo", "arguments": {"n": n}}), "PENDING"]

    def answer(self, count):
        for number in range(count):
            self.session.requests.append(self.request("q%d" % number, number))
        while self.transport.poll(self.gateway, limit=4):
            pass

    def compact(self, **limits):
        limits.setdefault("max_rows", 0)
        limits.setdefault("keep", 2)
        return compact_sheets(self.transport, self.gateway.db, self.gateway.channel, **limits)

    def ids(self, rows):
        return [row[0] for row in rows[1:]]

    def archived(self):
        return [row[0] for row in self.gateway.db.execute("SELECT id FROM archive ORDER BY rowid")]

    def test_oldest_pairs_move_to_the_archive_and_the_newest_stay(self):
        self.answer(5)
        self.assertEqual(self.compact(), 3)
        self.assertEqual(self.ids(self.session.requests), ["q3", "q4"])
        self.assertEqual(self.ids(self.session.responses), ["q3", "q4"])
        self.assertEqual(self.archived(), ["q0", "q1", "q2"])
        self.assertEqual(len(self.session.batches), 1)
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(self.transport.last_stats["read_mode"], "full")

    def test_archived_id_appended_again_replays_without_running_the_tool(self):
        self.answer(4)
        self.compact()
        self.session.requests.append(self.request("q0", 0))
        self.assertEqual(self.transport.poll(self.gateway), 1)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.session.responses[-1][0], "q0")

    def test_pending_quarantined_and_unjournaled_rows_stay(self):
        self.answer(4)
        self.session.requests.append(self.request("q0", 99))  # conflicting variant of q0
        self.session.requests.append(self.request("waiting"))
        self.gateway.db.execute("DELETE FROM rpc WHERE id='q1'")
        self.gateway.db.commit()
        self.assertEqual(self.compact(keep=1), 1)
        self.assertEqual(self.archived(), ["q2"])
        self.assertEqual(self.ids(self.session.requests), ["q0", "q1", "q3", "q0", "waiting"])
        self.assertEqual(self.ids(self.session.responses), ["q0", "q1", "q3"])

    def test_split_response_duplicates_and_blank_rows_are_removed_exactly(self):
        self.session.requests.append(self.request("big", "x" * 30000))
        self.session.requests.append([])
        self.answer(3)
        self.session.requests.append(self.session.requests[1][:])
        self.assertGreater(self.ids(self.session.responses).count("big"), 1)
        self.assertEqual(self.compact(keep=2), 2)
        self.assertEqual([row[0] for row in self.session.requests[1:] if row], ["q1", "q2"])
        self.assertEqual(self.ids(self.session.responses), ["q1", "q2"])

    def test_small_or_damaged_mailbox_is_left_alone(self):
        self.answer(5)
        self.assertEqual(self.compact(max_rows=200), 0)
        self.assertEqual(self.compact(max_rows=200, max_chars=100), 3)
        self.answer(5)
        self.session.responses[1][5] = "0" * 64
        self.assertEqual(self.compact(), 0)
        self.assertEqual(len(self.session.batches), 1)

    def test_request_appended_during_rotation_survives(self):
        self.answer(4)
        post = self.session.post

        def append_then_delete(url, **kwargs):
            self.session.requests.append(self.request("late"))
            return post(url, **kwargs)

        self.session.post = append_then_delete
        self.assertEqual(self.compact(), 2)
        self.assertEqual(self.ids(self.session.requests), ["q2", "q3", "late"])

    def test_ambiguous_delete_forces_a_full_read_and_no_reruns(self):
        self.answer(4)
        self.session.batch_failure = TimeoutError("applied before the connection dropped")
        with self.assertRaises(TimeoutError):
            self.compact()
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(self.transport.last_stats["read_mode"], "full")
        self.assertEqual(len(self.calls), 4)

    def test_failure_before_rows_move_keeps_them_and_a_retry_succeeds(self):
        self.answer(4)
        before = [row[:] for row in self.session.requests], [row[:] for row in self.session.responses]
        post = self.session.post

        def fail(url, **kwargs):
            raise TimeoutError("never reached the server")

        self.session.post = fail
        with self.assertRaises(TimeoutError):
            self.compact()
        self.assertEqual((self.session.requests, self.session.responses), before)
        self.assertEqual(self.transport.poll(self.gateway), 0)
        self.assertEqual(len(self.calls), 4)
        self.session.post = post
        self.assertEqual(self.compact(), 2)
        self.assertEqual(self.ids(self.session.requests), ["q2", "q3"])
        self.assertEqual(self.archived(), ["q0", "q1"])  # no duplicate copies

    def test_repeating_a_rotation_changes_nothing(self):
        self.answer(5)
        self.assertEqual(self.compact(), 3)
        before = [row[:] for row in self.session.requests], [row[:] for row in self.session.responses]
        self.assertEqual(self.compact(), 0)
        self.assertEqual((self.session.requests, self.session.responses), before)
        self.assertEqual(len(self.session.batches), 1)
        self.assertEqual(self.archived(), ["q0", "q1", "q2"])

    def test_multipart_response_reads_back_from_the_archive(self):
        text = "x" * 30000
        self.session.requests.append(self.request("big", text))
        self.answer(2)
        parts = [row[1] for row in self.session.responses[1:] if row[0] == "big"]
        self.assertGreater(len(parts), 1)
        self.assertEqual(self.compact(keep=2), 1)
        stored = self.gateway.db.execute(
            "SELECT request,response FROM archive WHERE id='big'").fetchone()
        self.assertEqual(json.loads(stored[0])["args"]["arguments"], {"n": text})
        self.assertEqual(stored[1], "".join(parts))

    def test_keep_must_leave_a_row(self):
        with self.assertRaises(ValueError):
            self.compact(keep=0)

    def test_idle_callback_is_rate_limited(self):
        now = [0]
        run = sheets_archiver(self.transport, self.gateway.db, self.gateway.channel,
                              clock=lambda: now[0])
        run()
        now[0] = 59
        run()
        self.assertEqual(len(self.session.reads), 1)
        now[0] = 60
        run()
        self.assertEqual(len(self.session.reads), 2)


if __name__ == "__main__":
    unittest.main()
