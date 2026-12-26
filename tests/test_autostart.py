from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from primus_gateway import autostart
from primus_gateway import __main__ as gateway
from primus_gateway.google_auth import AuthorizationRequired, get_credentials
from primus_gateway.process_lock import process_lock
from primus_gateway.profiles import DEFAULT, Profiles


class AutostartTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.client = root / "client.json"
        self.client.write_text("{}", encoding="utf-8")
        self.store = Profiles(root / "profiles")
        self.store.save(dict(DEFAULT, name="valar", mailbox="saved-sheet", credential=str(self.client)))
        self.folder = self.store.runtime("valar")
        self.output = redirect_stdout(StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def test_worker_reuses_saved_configuration_and_recovers_in_place(self):
        def fake_main(args, *, report, reconnect):
            self.assertTrue(reconnect)
            for flag, value in (("--sheets", "saved-sheet"), ("--database", self.folder / "rpc.sqlite3"),
                                ("--token-file", self.folder / "token-sheets.json")):
                self.assertEqual(args[args.index(flag) + 1], str(value))
            self.assertNotIn("--create-sheets", args)
            report("TRANSPORT | connection lost; retry in 6 s")
            self.assertEqual(autostart.read_status(self.store, "valar"), "retrying")
            report("ONLINE | responses=0")
            self.assertEqual(autostart.read_status(self.store, "valar"), "online")

        with patch.object(gateway, "main", side_effect=fake_main):
            self.assertEqual(autostart.run(self.store, "valar", reconnect=True), 0)
        self.assertEqual(autostart.read_status(self.store, "valar"), "stopped")

    def test_missing_consent_pauses_background_start(self):
        with patch.object(gateway, "main", side_effect=AuthorizationRequired) as start:
            self.assertEqual(autostart.run(self.store, "valar"), 1)
        self.assertFalse(start.call_args.kwargs["reconnect"])
        self.assertEqual(autostart.read_status(self.store, "valar"), "auth_required")

    def test_stop_and_duplicate_worker_do_not_open_a_connection(self):
        with patch.object(gateway, "main") as start:
            with process_lock(autostart.WORKER_LOCK, root=self.folder):
                self.assertEqual(autostart.run(self.store, "valar"), 0)
            (self.folder / autostart.STOP_FILE).touch()
            self.assertEqual(autostart.run(self.store, "valar"), 0)
        start.assert_not_called()

    def test_oauth_noninteractive_does_not_open_browser(self):
        try:
            from google_auth_oauthlib.flow import InstalledAppFlow
        except ImportError:
            self.skipTest("Google transport dependencies unavailable")
        with patch.object(InstalledAppFlow, "from_client_secrets_file") as flow:
            with self.assertRaises(AuthorizationRequired):
                get_credentials(oauth_client=self.client, token_file=self.folder / "token.json",
                                interactive=False)
        flow.assert_not_called()

    def test_connection_retry_before_first_poll(self):
        try:
            from google.auth.exceptions import TransportError
        except ImportError:
            self.skipTest("Google transport dependencies unavailable")
        from primus_gateway.transport import PollSchedule

        args = autostart.command_args(self.store.load("valar"), self.folder)
        with patch.object(gateway, "get_credentials", side_effect=[TransportError(), object()]) as credentials, \
                patch.object(PollSchedule, "failed", return_value=0), \
                patch("google.auth.transport.requests.AuthorizedSession"), \
                patch.object(gateway.SheetsTransport, "serve", return_value="stop") as serve, \
                patch.object(gateway, "process_lock", wraps=lambda name: process_lock(name, root=self.folder)):
            lines = []
            gateway.main(args, report=lines.append)
        self.assertEqual(credentials.call_count, 2)
        self.assertFalse(credentials.call_args.kwargs["interactive"])
        self.assertTrue(any(line.startswith("TRANSPORT") for line in lines))
        self.assertFalse(any(line.startswith("ONLINE") for line in lines))
        serve.assert_called_once()
