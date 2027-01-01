import json
import tempfile
import unittest
from pathlib import Path

from primus_gateway import spill
from primus_gateway.core import Gateway, Registry
from primus_gateway.google_sheets import (
    REQUEST_HEADER, RESPONSE_HEADER, SheetsTransport, canonical, responses_from,
)


class Reply:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def json(self):
        return self.value

    def raise_for_status(self):
        if self.error:
            raise self.error


class FakeSession:
    def __init__(self):
        self.requests = [REQUEST_HEADER[:]]
        self.responses = [RESPONSE_HEADER[:]]
        self.uploads = []
        self.fail_upload = False

    def get(self, url, **kwargs):
        ranges = [value for key, value in kwargs["params"] if key == "ranges"]
        columns = {"Requests!A1:D": (self.requests, 0, 4),
                   "Responses!A1:G": (self.responses, 0, 7),
                   "Responses!A1:A": (self.responses, 0, 1),
                   "Responses!B1": (self.responses[:1], 1, 2),
                   "Responses!C1:G": (self.responses, 2, 7)}
        values = []
        for name in ranges:
            rows, start, end = columns[name]
            projected = [row[start:end] for row in rows]
            for row in projected:
                while row and row[-1] == "":
                    row.pop()
            while projected and not projected[-1]:
                projected.pop()
            values.append({"values": projected})
        return Reply({"valueRanges": values})

    def post(self, url, **kwargs):
        if url == spill.UPLOAD_URL:
            if self.fail_upload:
                raise RuntimeError("drive unavailable")
            self.uploads.append(kwargs)
            return Reply({"id": "file-%d" % len(self.uploads),
                          "webViewLink": "https://drive.google.com/file/d/f%d/view" % len(self.uploads)})
        self.responses.extend(kwargs["json"]["values"])
        return Reply()


class SpillTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.registry = Registry()
        self.registry.add("demo.big", lambda a: {"text": "z" * 20000, "chars": "zął"},
                          "big", {}, enabled=True, read_only=True)
        self.registry.add("demo.small", lambda a: {"ok": True, "chars": "ąż"},
                          "small", {}, enabled=True, read_only=True)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.gateway = Gateway(self.registry, Path(self.temp.name) / "rpc.db", "sheets:abc")
        self.addCleanup(self.gateway.close)

    def request(self, rid="big", tool="demo.big"):
        self.session.requests.append(
            [rid, "tools.call", json.dumps({"tool": tool, "arguments": {}}), "PENDING"])

    def test_transport_replaces_a_large_response_with_one_drive_pointer(self):
        self.request()
        messages = []
        transport = SheetsTransport(self.session, "abc", compact=True, spill=1000,
                                    spill_folder="folder123", report=messages.append)
        self.assertEqual(transport.poll(self.gateway), 1)
        self.assertEqual(len(self.session.uploads), 1)
        upload = self.session.uploads[0]
        self.assertEqual(upload["params"], {"uploadType": "multipart",
                                            "fields": "id,webViewLink"})
        self.assertIn(b'"name":"primus-big.json"', upload["data"])
        self.assertIn(b'"parents":["folder123"]', upload["data"])
        self.assertIn("zął".encode("utf-8"), upload["data"])
        decoded = responses_from(self.session.responses)["big"][1]
        pointer = decoded["result"]["spilled"]
        self.assertEqual(pointer["file_id"], "file-1")
        self.assertEqual(pointer["bytes"], len(spill.payload({"result": {"text": "z" * 20000, "chars": "zął"}})))
        self.assertTrue(any("spilled" in line for line in messages))
        # Replaying the same journaled request reuses the cached file link.
        raw = canonical({"op": "tools.call",
                         "args": {"tool": "demo.big", "arguments": {}}})
        same = spill.spill_answer(
            self.gateway.db, "sheets:abc", self.session, "big", raw,
            {"result": {"text": "z" * 20000, "chars": "zął"}}, threshold=1000)
        self.assertEqual(same["result"]["spilled"]["url"], pointer["url"])
        self.assertEqual(len(self.session.uploads), 1)

    def test_small_responses_stay_in_rows_and_upload_failure_falls_back(self):
        self.request("small", tool="demo.small")
        self.request("big")
        transport = SheetsTransport(self.session, "abc", compact=True, spill=1000)
        self.session.fail_upload = True
        self.assertEqual(transport.poll(self.gateway, limit=2), 2)
        decoded = responses_from(self.session.responses)
        self.assertEqual(decoded["small"][1], {"result": {"ok": True, "chars": "ąż"}})
        self.assertEqual(decoded["big"][1]["result"]["text"], "z" * 20000)
        self.assertEqual(len(self.session.uploads), 0)


    def test_response_above_max_response_spills_unpaged_and_falls_back_to_paging(self):
        self.registry.add("demo.huge", lambda a: {"text": "h" * 50000},
                          "huge", {}, enabled=True, read_only=True)
        self.request("huge", tool="demo.huge")
        transport = SheetsTransport(self.session, "abc", compact=True,
                                    spill=spill.DEFAULT_THRESHOLD)
        self.assertEqual(transport.poll(self.gateway), 1)
        self.assertEqual(len(self.session.uploads), 1)
        uploaded = self.session.uploads[0]["data"]
        self.assertNotIn(b'"paged"', uploaded)
        self.assertIn(b"h" * 50000, uploaded)
        self.request("huge2", tool="demo.huge")
        self.session.fail_upload = True
        self.assertEqual(transport.poll(self.gateway), 1)
        decoded = responses_from(self.session.responses)["huge2"][1]
        self.assertIn("paged", decoded["result"])


if __name__ == "__main__":
    unittest.main()
