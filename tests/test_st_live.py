import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from primus_gateway.core import Gateway, Registry, ToolError, encode
from primus_gateway.modules import ModuleManager
from primus_gateway.rest import RestGateway, generate_token
from primus_gateway.st_live import CdpSillyTavernDriver, SillyTavernLiveModule
from primus_gateway.st_simulator import SimulatedSillyTavern, default_state

CONTROL = "sillytavern.control"
GENERATE = "sillytavern.generate"


def make_registry(driver, config=None, permissions=(CONTROL, GENERATE)):
    registry = Registry()
    manager = ModuleManager(registry, permissions=permissions)
    manager.add(SillyTavernLiveModule(driver=driver),
                config if config is not None else {"allow_generation": True})
    manager.load()
    return manager, registry


def call(registry, tool, **arguments):
    return registry.call("tools.call", {"tool": tool, "arguments": arguments})


def tool_error(test, registry, tool, code, **arguments):
    with test.assertRaises(ToolError) as caught:
        call(registry, tool, **arguments)
    test.assertEqual(caught.exception.code, code)


class SillyTavernLiveTest(unittest.TestCase):
    def driver(self, **options):
        return SimulatedSillyTavern(**options)

    def open_hero_intro(self, registry):
        return call(registry, "st.live.session.open", character="Hero", chat="intro")

    def test_health_profiles_sessions_and_open_existing(self):
        driver = self.driver()
        manager, registry = make_registry(driver, {"allow_generation": False},
                                          permissions=(CONTROL,))
        report = manager.report()[0]
        self.assertEqual(report["status"], "enabled")
        self.assertEqual(report["permissions"], [CONTROL])
        expected = {
            "st.live.health", "st.live.profiles.list", "st.live.sessions.list",
            "st.live.session.open", "st.live.history.read", "st.live.context.prepare",
            "st.live.message.send", "st.live.generate", "st.live.response.read",
            "st.live.turn.approve", "st.live.generate.cancel", "st.live.status",
        }
        self.assertEqual(set(report["operations"]), expected)
        for name in ("st.live.health", "st.live.profiles.list", "st.live.sessions.list",
                     "st.live.history.read", "st.live.context.prepare",
                     "st.live.response.read", "st.live.status"):
            self.assertTrue(registry.tools[name][1]["read_only"], name)
            self.assertFalse(registry.tools[name][1]["writes_local"], name)
        for name in ("st.live.session.open", "st.live.message.send", "st.live.generate",
                     "st.live.turn.approve", "st.live.generate.cancel"):
            self.assertFalse(registry.tools[name][1]["read_only"], name)
            self.assertTrue(registry.tools[name][1]["writes_local"], name)

        health = call(registry, "st.live.health")
        self.assertEqual(health, {"available": True, "driver": "simulator",
                                  "session_open": False})
        profiles = call(registry, "st.live.profiles.list")
        self.assertEqual(profiles["total"], 3)
        ids = [row["id"] for row in profiles["profiles"]]
        self.assertIn("default-user", ids)
        self.assertIn("sim-connection", ids)
        kinds = {row["kind"] for row in profiles["profiles"]}
        self.assertEqual(kinds, {"user", "connection"})
        page = call(registry, "st.live.profiles.list", offset=1, limit=1)
        self.assertEqual(len(page["profiles"]), 1)
        self.assertEqual(page["next"], 2)

        sessions = call(registry, "st.live.sessions.list")
        self.assertEqual([(row["character"], row["chat"]) for row in sessions["sessions"]], [
            ("Hero", "intro"), ("Hero", "second"), ("Mentor", "intro"),
        ])
        self.assertEqual(sessions["total"], 3)
        page = call(registry, "st.live.sessions.list", limit=2)
        self.assertEqual(page["next"], 2)

        tool_error(self, registry, "st.live.session.open", "session_not_found",
                   character="Hero", chat="missing")
        tool_error(self, registry, "st.live.session.open", "session_not_found",
                   character="Nobody", chat="intro")
        tool_error(self, registry, "st.live.history.read", "no_session")
        opened = self.open_hero_intro(registry)
        self.assertEqual(opened, {"session": {"character": "Hero", "chat": "intro"},
                                  "history_count": 1})
        history = call(registry, "st.live.history.read")
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["messages"][0]["role"], "assistant")
        self.assertEqual(history["messages"][0]["text"], "Hello, traveler.")
        status = call(registry, "st.live.status")
        self.assertTrue(status["available"])
        self.assertFalse(status["generating"])
        self.assertEqual(status["session"], {"character": "Hero", "chat": "intro"})
        self.assertEqual(status["model"], {"generation_enabled": False})
        self.assertEqual(driver.state["model_calls"], 0)

    def test_open_send_generate_approve_history_restart_resume(self):
        state = default_state()
        driver = self.driver(state=state)
        manager, registry = make_registry(driver, {"allow_generation": True})
        self.open_hero_intro(registry)

        sent = call(registry, "st.live.message.send", text="Hello there",
                    idempotency_key="msg-1")
        self.assertEqual(sent["history_count"], 2)
        self.assertFalse(sent["already_present"])
        self.assertEqual(sent["message"]["role"], "user")
        self.assertEqual(sent["message"]["gateway"]["message_id"], "msg-1")

        generated = call(registry, "st.live.generate", idempotency_key="gen-1")
        self.assertEqual(generated["status"], "pending_approval")
        self.assertEqual(generated["generation_id"], "gen-1")
        self.assertEqual(generated["turn_id"], "turn:gen-1")
        self.assertEqual(generated["reply"]["text"], "Simulated reply to: Hello there")
        self.assertTrue(generated["reply"]["pending_approval"])
        self.assertFalse(generated["reply"]["approved"])
        self.assertEqual(state["model_calls"], 1)

        # A generated reply must be approved before another gateway message.
        tool_error(self, registry, "st.live.message.send", "turn_not_approved",
                   text="Next", idempotency_key="msg-blocked")
        status = call(registry, "st.live.status")
        self.assertEqual(status["last_turn"]["status"], "pending_approval")
        self.assertFalse(status["generating"])

        approved = call(registry, "st.live.turn.approve", turn_id="turn:gen-1")
        self.assertEqual(approved["status"], "approved")
        self.assertFalse(approved["already_approved"])
        self.assertEqual(approved["reply_index"], 2)
        self.assertEqual(approved["history_count"], 3)
        again = call(registry, "st.live.turn.approve", turn_id="turn:gen-1")
        self.assertTrue(again["already_approved"])
        self.assertEqual(again["history_count"], 3)

        history = call(registry, "st.live.history.read")
        self.assertEqual(history["total"], 3)
        self.assertEqual([m["role"] for m in history["messages"]],
                         ["assistant", "user", "assistant"])
        self.assertEqual(history["messages"][1]["text"], "Hello there")
        self.assertEqual(history["messages"][2]["text"],
                         "Simulated reply to: Hello there")
        self.assertEqual(history["messages"][2]["gateway"]["turn_status"], "approved")
        self.assertEqual(state["model_calls"], 1)

        # Gateway restart: a fresh module instance sees the same ST state.
        manager.close()
        driver.restart()  # simulated ST/browser restart clears UI state, not chats
        restarted_driver = self.driver(state=state)
        _, restarted_registry = make_registry(
            restarted_driver, {"allow_generation": True})
        status = call(restarted_registry, "st.live.status")
        self.assertTrue(status["available"])
        self.assertIsNone(status["session"])
        self.assertEqual(status["last_turn"], None)
        resumed = call(restarted_registry, "st.live.session.open",
                       character="Hero", chat="intro")
        self.assertEqual(resumed["history_count"], 3)
        resumed_history = call(restarted_registry, "st.live.history.read")
        self.assertEqual(resumed_history["total"], 3)
        self.assertEqual(resumed_history["messages"][2]["gateway"]["turn_status"],
                         "approved")
        self.assertEqual(resumed_history["messages"][2]["text"],
                         "Simulated reply to: Hello there")
        self.assertEqual(state["model_calls"], 1)

    def test_timeout_retry_cancel_and_no_duplicate_turns(self):
        state = default_state()
        driver = self.driver(state=state, delay=0.25)
        manager, registry = make_registry(driver, {
            "allow_generation": True, "generation_timeout": 0.05})
        self.open_hero_intro(registry)
        call(registry, "st.live.message.send", text="Slow turn",
             idempotency_key="msg-slow")
        first = call(registry, "st.live.generate", idempotency_key="gen-slow",
                     timeout=0.02)
        self.assertEqual(first["status"], "generating")
        timeout_status = call(registry, "st.live.response.read",
                              generation_id="gen-slow", timeout=0)
        self.assertEqual(timeout_status["status"], "generating")
        self.assertIsNone(timeout_status["reply"])
        # Retrying the same generation id must not call the model twice.
        completed = call(registry, "st.live.generate", idempotency_key="gen-slow",
                         timeout=2)
        self.assertEqual(completed["status"], "pending_approval")
        self.assertEqual(state["model_calls"], 1)
        self.assertEqual(len(state["sessions"]["Hero::intro"]["messages"]), 3)
        # Response waiting and pagination.
        waited = call(registry, "st.live.response.read", generation_id="gen-slow",
                      timeout=1)
        self.assertEqual(waited["status"], "pending_approval")
        paged = call(registry, "st.live.response.read", generation_id="gen-slow",
                     offset=0, limit=5)
        self.assertEqual(paged["reply"]["text"], "Simul")
        self.assertEqual(paged["reply"]["next"], 5)
        self.assertEqual(paged["reply"]["text_length"], len("Simulated reply to: Slow turn"))
        second_page = call(registry, "st.live.response.read",
                           generation_id="gen-slow", offset=5, limit=100)
        self.assertEqual(paged["reply"]["text"] + second_page["reply"]["text"],
                         "Simulated reply to: Slow turn")

        # Retrying message.send with the same key never appends a second message.
        duplicate = call(registry, "st.live.message.send", text="Slow turn",
                         idempotency_key="msg-slow")
        self.assertTrue(duplicate["already_present"])
        self.assertEqual(duplicate["history_count"], 3)
        # Approving twice is idempotent.
        lookup = call(registry, "st.live.history.read")
        turn_id = lookup["messages"][2]["gateway"]["turn_id"]
        call(registry, "st.live.turn.approve", turn_id=turn_id)
        again = call(registry, "st.live.turn.approve", turn_id=turn_id)
        self.assertTrue(again["already_approved"])
        self.assertEqual(len(state["sessions"]["Hero::intro"]["messages"]), 3)

        # Cancellation keeps partial/no reply out of approved history.
        call(registry, "st.live.session.open", character="Hero", chat="second")
        call(registry, "st.live.message.send", text="Cancel me",
             idempotency_key="msg-cancel")
        started = call(registry, "st.live.generate", idempotency_key="gen-cancel",
                       timeout=0)
        self.assertEqual(started["status"], "generating")
        cancelled = call(registry, "st.live.generate.cancel")
        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(cancelled["status"], "cancelled")
        time.sleep(0.3)
        cancelled_status = call(registry, "st.live.response.read",
                                generation_id="gen-cancel")
        self.assertEqual(cancelled_status["status"], "cancelled")
        self.assertIsNone(cancelled_status["reply"])
        self.assertEqual(len(state["sessions"]["Hero::second"]["messages"]), 2)
        calls_before = state["model_calls"]
        retried = call(registry, "st.live.generate", idempotency_key="gen-cancel",
                       timeout=0)
        self.assertEqual(retried["status"], "cancelled")
        self.assertEqual(state["model_calls"], calls_before)
        status = call(registry, "st.live.status")
        self.assertFalse(status["generating"])

    def test_context_preparation_never_calls_model_and_is_separate(self):
        state = default_state()
        driver = self.driver(state=state)
        manager, registry = make_registry(driver, {"allow_generation": False},
                                          permissions=(CONTROL,))
        self.open_hero_intro(registry)
        call(registry, "st.live.message.send", text="Prepared for external model",
             idempotency_key="msg-context")
        context = call(registry, "st.live.context.prepare")
        self.assertEqual(context["kind"], "external_model_context")
        self.assertIs(context["model_called"], False)
        self.assertEqual(context["session"], {"character": "Hero", "chat": "intro"})
        self.assertEqual(context["character"], "Hero")
        self.assertEqual(context["format"], "chat_messages")
        self.assertTrue(any("Prepared for external model" in item["content"]
                            for item in context["messages"]))
        self.assertEqual(state["model_calls"], 0)
        tool_error(self, registry, "st.live.generate", "generation_disabled",
                   idempotency_key="gen-disabled")
        self.assertEqual(state["model_calls"], 0)

        # With generation enabled, explicit generate uses the ST-configured model,
        # while context preparation remains model-free.
        driver2 = self.driver(state=state)
        _, registry2 = make_registry(driver2, {"allow_generation": True})
        call(registry2, "st.live.session.open", character="Hero", chat="intro")
        generate = call(registry2, "st.live.generate", idempotency_key="gen-explicit")
        self.assertEqual(generate["status"], "pending_approval")
        self.assertEqual(state["model_calls"], 1)
        context2 = call(registry2, "st.live.context.prepare")
        self.assertIs(context2["model_called"], False)
        self.assertEqual(state["model_calls"], 1)

    def test_validation_hook_and_quarantine_are_not_bypassed(self):
        def validator(event, payload):
            if event == "generate" and any(
                    "BLOCKED" in item.get("text", "") for item in payload.get("messages", [])):
                return "block"
            return None

        state = default_state()
        driver = self.driver(state=state, validator=validator)
        _, registry = make_registry(driver, {"allow_generation": True})
        self.open_hero_intro(registry)
        call(registry, "st.live.message.send", text="BLOCKED by campaign gate",
             idempotency_key="msg-block")
        blocked = call(registry, "st.live.generate", idempotency_key="gen-block")
        self.assertEqual(blocked["status"], "blocked")
        self.assertIsNone(blocked["reply"])
        self.assertEqual(state["model_calls"], 0)
        tool_error(self, registry, "st.live.turn.approve", "turn_not_ready",
                   turn_id="turn:gen-block")
        self.assertEqual(len(state["sessions"]["Hero::intro"]["messages"]), 2)

        state2 = default_state()
        quarantined_driver = self.driver(state=state2, quarantine_reply=True)
        _, registry2 = make_registry(quarantined_driver, {"allow_generation": True})
        self.open_hero_intro(registry2)
        call(registry2, "st.live.message.send", text="Bad narration",
             idempotency_key="msg-q")
        generated = call(registry2, "st.live.generate", idempotency_key="gen-q")
        self.assertEqual(generated["status"], "blocked")
        self.assertTrue(generated["reply"]["quarantined"])
        tool_error(self, registry2, "st.live.turn.approve", "turn_quarantined",
                   turn_id="turn:gen-q")
        history = call(registry2, "st.live.history.read")
        self.assertTrue(history["messages"][-1]["quarantined"])
        self.assertNotEqual(history["messages"][-1]["gateway"].get("turn_status"),
                            "approved")

    def test_permissions_invalid_config_and_limits(self):
        driver = self.driver()
        manager, registry = make_registry(driver, {"allow_generation": False},
                                          permissions=())
        self.assertEqual(manager.report()[0]["status"], "failed")
        self.assertEqual(manager.report()[0]["error"], "missing_permissions")
        self.assertFalse(any(name.startswith("st.live.") for name in registry.tools))

        manager, registry = make_registry(driver, {"allow_generation": True},
                                          permissions=(CONTROL,))
        self.assertEqual(manager.report()[0]["error"], "missing_permissions")
        self.assertEqual(manager.report()[0]["missing_permissions"], [GENERATE])
        self.assertFalse(any(name.startswith("st.live.") for name in registry.tools))

        invalid_configs = [
            {"allow_generation": "yes"},
            {"allow_generation": True, "backend": "other"},
            {"allow_generation": True, "backend": "cdp"},
            {"allow_generation": True, "backend": "cdp",
             "st_url": "http://127.0.0.1:8000"},
            {"allow_generation": True, "backend": "cdp",
             "st_url": "http://example.com:8000", "cdp_url": "http://127.0.0.1:9222"},
            {"allow_generation": True, "backend": "cdp",
             "st_url": "http://user:pass@127.0.0.1:8000",
             "cdp_url": "http://127.0.0.1:9222"},
            {"allow_generation": True, "backend": "cdp",
             "st_url": "http://127.0.0.1:8000", "cdp_url": "http://127.0.0.1:9222",
             "extra": True},
            {"allow_generation": True, "timeout": 0.01},
            {"allow_generation": True, "generation_timeout": 301},
        ]
        for config in invalid_configs:
            with self.subTest(config=config):
                registry = Registry()
                manager = ModuleManager(registry, permissions=(CONTROL, GENERATE))
                manager.add(SillyTavernLiveModule(), config)
                manager.load()
                self.assertEqual(manager.report()[0]["status"], "failed")
                self.assertEqual(manager.report()[0]["error"], "invalid_config")

        valid = Registry()
        manager = ModuleManager(valid, permissions=(CONTROL,))
        manager.add(SillyTavernLiveModule(), {
            "backend": "simulator", "allow_generation": False})
        manager.load()
        self.assertEqual(manager.report()[0]["status"], "enabled")
        self.assertIn("st.live.health", valid.tools)

        manager, registry = make_registry(self.driver(), {"allow_generation": True})
        self.open_hero_intro(registry)
        tool_error(self, registry, "st.live.history.read", "invalid_arguments", limit=101)
        tool_error(self, registry, "st.live.history.read", "invalid_arguments", offset=-1)
        tool_error(self, registry, "st.live.message.send", "invalid_arguments", text="")
        tool_error(self, registry, "st.live.message.send", "invalid_arguments",
                   text="x" * 20001)
        tool_error(self, registry, "st.live.message.send", "invalid_arguments",
                   text="ok", idempotency_key="bad key!")
        tool_error(self, registry, "st.live.response.read", "no_response")
        tool_error(self, registry, "st.live.response.read", "generation_not_found",
                   generation_id="missing")
        tool_error(self, registry, "st.live.turn.approve", "turn_not_found",
                   turn_id="turn:missing")
        tool_error(self, registry, "st.live.generate", "invalid_arguments",
                   timeout=-1)
        tool_error(self, registry, "st.live.generate", "invalid_arguments",
                   timeout=301)

        # Long history text is bounded; full assistant replies use response.read.
        long_text = "y" * 5000
        call(registry, "st.live.message.send", text=long_text,
             idempotency_key="msg-long")
        call(registry, "st.live.generate", idempotency_key="gen-long")
        history = call(registry, "st.live.history.read")
        last = history["messages"][-1]
        self.assertEqual(len(last["text"]), 4000)
        self.assertEqual(last["text_length"], len("Simulated reply to: " + long_text))
        self.assertTrue(last["truncated"])
        response = call(registry, "st.live.response.read", generation_id="gen-long",
                        offset=4000, limit=10)
        self.assertEqual(response["reply"]["offset"], 4000)
        self.assertEqual(len(response["reply"]["text"]), 10)
        self.assertEqual(response["reply"]["next"], 4010)

    def test_unavailable_driver_health_and_status(self):
        driver = self.driver()
        _, registry = make_registry(driver, {"allow_generation": True})
        self.open_hero_intro(registry)
        driver.available = False
        health = call(registry, "st.live.health")
        self.assertFalse(health["available"])
        self.assertEqual(health["reason"], "st_unavailable")
        status = call(registry, "st.live.status")
        self.assertFalse(status["available"])
        self.assertEqual(status["reason"], "st_unavailable")
        tool_error(self, registry, "st.live.history.read", "st_unavailable")
        tool_error(self, registry, "st.live.message.send", "st_unavailable",
                   text="hello", idempotency_key="k")
        driver.available = True
        self.assertTrue(call(registry, "st.live.health")["available"])

    def test_transport_consistency_rest_mcp_and_journal_retries(self):
        state = default_state()
        driver = self.driver(state=state)
        manager, registry = make_registry(driver, {"allow_generation": True})
        gateway = Gateway(registry, ":memory:", "st-live-transport")
        self.addCleanup(gateway.close)
        read_token, read_meta = generate_token(scopes=("read",))
        write_token, write_meta = generate_token(scopes=("read", "write"))
        rest = RestGateway(gateway, {read_token: read_meta, write_token: write_meta})
        read_headers = {"Authorization": "Bearer " + read_token}
        write_headers = {"Authorization": "Bearer " + write_token}

        expected = call(registry, "st.live.sessions.list")
        status, payload = rest.handle_request(
            "POST", "/api/v1/call", read_headers,
            json.dumps({"tool": "st.live.sessions.list", "arguments": {}}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(payload, expected)
        status, payload = rest.handle_request(
            "POST", "/mcp", read_headers,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "st_live_sessions_list",
                                   "arguments": {}}}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload["result"]["content"][0]["text"]), expected)

        # Mutating control operations need write scope over REST.
        body = json.dumps({"tool": "st.live.session.open",
                           "arguments": {"character": "Hero", "chat": "intro"}}).encode()
        with self.assertRaises(Exception) as caught:
            rest.handle_request("POST", "/api/v1/call", read_headers, body)
        self.assertEqual(getattr(caught.exception, "status", None), 403)
        status, opened = rest.handle_request(
            "POST", "/api/v1/call", dict(write_headers, **{"Idempotency-Key": "open-1"}), body)
        self.assertEqual(status, 200)
        self.assertEqual(opened["session"], {"character": "Hero", "chat": "intro"})

        send_body = json.dumps({"tool": "st.live.message.send", "arguments": {
            "text": "Transport turn", "idempotency_key": "transport-msg"}}).encode()
        status, first = rest.handle_request(
            "POST", "/api/v1/call",
            dict(write_headers, **{"Idempotency-Key": "send-req-1"}), send_body)
        self.assertEqual(status, 200)
        # Exact journal replay returns the same answer without executing again.
        status, replay = rest.handle_request(
            "POST", "/api/v1/call",
            dict(write_headers, **{"Idempotency-Key": "send-req-1"}), send_body)
        self.assertEqual(status, 200)
        self.assertEqual(replay, first)
        # New request id with the same module idempotency key is also safe.
        status, duplicate = rest.handle_request(
            "POST", "/api/v1/call",
            dict(write_headers, **{"Idempotency-Key": "send-req-2"}), send_body)
        self.assertEqual(status, 200)
        self.assertTrue(duplicate["already_present"])
        self.assertEqual(len(state["sessions"]["Hero::intro"]["messages"]), 2)

        gen_body = json.dumps({"tool": "st.live.generate",
                               "arguments": {"idempotency_key": "transport-gen"}}).encode()
        status, generated = rest.handle_request(
            "POST", "/api/v1/call",
            dict(write_headers, **{"Idempotency-Key": "gen-req-1"}), gen_body)
        self.assertEqual(status, 200)
        self.assertEqual(generated["status"], "pending_approval")
        status, context = rest.handle_request(
            "POST", "/api/v1/call", read_headers,
            json.dumps({"tool": "st.live.context.prepare", "arguments": {}}).encode())
        self.assertEqual(status, 200)
        self.assertIs(context["model_called"], False)
        status, tools = rest.handle_request(
            "GET", "/api/v1/tools?limit=50", read_headers, b"")
        self.assertEqual(status, 200)
        for name in ("st.live.health", "st.live.status", "st.live.generate"):
            self.assertIn(name, tools["tools"])
        status, listed = rest.handle_request(
            "POST", "/mcp", read_headers,
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                        "params": {}}).encode())
        self.assertEqual(status, 200)
        names = {item["name"] for item in listed["result"]["tools"]}
        self.assertIn("st_live_health", names)
        self.assertIn("st_live_generate", names)
        self.assertEqual(state["model_calls"], 1)

    def test_cli_simulator_config_and_module_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "st-live.json"
            config_path.write_text(json.dumps({
                "backend": "simulator", "allow_generation": True}), encoding="utf-8")
            database = Path(tmp) / "never.sqlite"
            command = [sys.executable, "-m", "primus_gateway",
                       "--database", str(database)]
            listed = subprocess.run(
                [*command, "--list-tools-json", "--module-config",
                 "sillytavern_live=@" + str(config_path)],
                capture_output=True, text=True, check=True, timeout=30)
            rows = {row["name"]: row for row in json.loads(listed.stdout)}
            for name in ("st.live.health", "st.live.session.open",
                         "st.live.context.prepare", "st.live.generate",
                         "st.live.generate.cancel", "st.live.status"):
                self.assertTrue(rows[name], name)
            modules = subprocess.run(
                [*command, "--list-modules-json", "--module-config",
                 "sillytavern_live=" + json.dumps({
                     "backend": "simulator", "allow_generation": True})],
                capture_output=True, text=True, check=True, timeout=30)
            reports = {row["name"]: row for row in json.loads(modules.stdout)}
            self.assertEqual(reports["sillytavern_live"]["status"], "enabled")
            self.assertEqual(reports["sillytavern_live"]["permissions"],
                             [CONTROL, GENERATE])
            self.assertEqual(reports["sillytavern"]["status"], "disabled")
            self.assertEqual(reports["sillytavern_live"]["source"], "builtin")
            self.assertFalse(database.exists())
            disabled = subprocess.run(
                [*command, "--list-tools-json", "--module-config",
                 "sillytavern_live=" + json.dumps({"backend": "simulator"}),
                 "--disable-module", "sillytavern_live"],
                capture_output=True, text=True, check=True, timeout=30)
            self.assertEqual(json.loads(disabled.stdout), [])

    def test_cdp_driver_config_is_loopback_only(self):
        with self.assertRaises(ValueError):
            CdpSillyTavernDriver("http://example.com:8000", "http://127.0.0.1:9222")
        with self.assertRaises(ValueError):
            CdpSillyTavernDriver("http://127.0.0.1:8000", "http://127.0.0.1:9222/path?x=1")
        driver = CdpSillyTavernDriver("http://127.0.0.1:8000/", "http://127.0.0.1:9222")
        self.assertEqual(driver.st_url, "http://127.0.0.1:8000")
        self.assertEqual(driver.cdp_url, "http://127.0.0.1:9222")
        driver.close()


if __name__ == "__main__":
    unittest.main()
