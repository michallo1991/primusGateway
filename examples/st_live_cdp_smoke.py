"""Opt-in real ST/CDP smoke for the experimental sillytavern_live module.

Uses an isolated temporary SillyTavern data root, a fresh headless Chrome
profile and a deterministic local OpenAI-compatible provider. It never opens
the production ST profile, never opens a visible browser and never calls a paid
provider.

    python examples/st_live_cdp_smoke.py --sillytavern C:\\Tools\\SillyTavern
"""
import argparse
import base64
import json
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from primus_gateway.core import ToolError  # noqa: E402
from primus_gateway.st_live import CdpSillyTavernDriver  # noqa: E402


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _card_png(card):
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))
    text = base64.b64encode(json.dumps(card).encode("utf-8")).decode("ascii")
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x40\x80\xc0"))
            + chunk(b"tEXt", b"chara\x00" + text.encode("ascii"))
            + chunk(b"IEND", b""))


class DeterministicProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _json(self, value, status=200):
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            self._json({"object": "list", "data": [{"id": "st-sim-model", "object": "model"}]})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path != "/v1/chat/completions":
            self._json({"error": "not found"}, 404)
            return
        self.server.calls += 1
        self._json({
            "id": "sim", "object": "chat.completion", "model": body.get("model", "st-sim-model"),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant",
                                     "content": "REAL_ST_SIM_REPLY"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        })


def _wait_http(url, process, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("process exited with code %s" % process.returncode)
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status < 500:
                    return
        except Exception:
            time.sleep(0.2)
    raise TimeoutError(url)


def _stop(process):
    if process is None or process.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       capture_output=True, check=False)
    else:
        process.terminate()
    try:
        process.wait(timeout=5)
    except Exception:
        process.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sillytavern", type=Path, required=True)
    parser.add_argument("--chrome", type=Path, required=True)
    parser.add_argument("--node", default=shutil.which("node"))
    args = parser.parse_args()
    st_dir = args.sillytavern.resolve()
    if not (st_dir / "server.js").is_file() or not args.chrome.is_file() or not args.node:
        parser.error("provide a SillyTavern install, Chrome executable and Node.js")

    with tempfile.TemporaryDirectory(prefix="st-live-smoke-",
                                     ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        profile = root / "data" / "default-user"
        (profile / "characters").mkdir(parents=True)
        (profile / "chats" / "Hero").mkdir(parents=True)
        # Copy only ST's compiled frontend cache (not any user profile data).
        cache = st_dir / "data" / "_webpack"
        if cache.is_dir():
            shutil.copytree(cache, root / "data" / "_webpack")
        provider = ThreadingHTTPServer(("127.0.0.1", 0), DeterministicProvider)
        provider.calls = 0
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        provider_url = "http://127.0.0.1:%d/v1" % provider.server_port
        card = {
            "spec": "chara_card_v2", "spec_version": "2.0",
            "data": {"name": "Hero", "description": "Synthetic hero",
                     "personality": "kind", "scenario": "Test room",
                     "first_mes": "Hello from synthetic ST!", "mes_example": "",
                     "creator_notes": "", "system_prompt": "",
                     "post_history_instructions": "", "tags": [],
                     "creator": "test", "character_version": "1",
                     "alternate_greetings": [], "extensions": {}},
        }
        (profile / "characters" / "Hero.png").write_bytes(_card_png(card))
        header = {"user_name": "User", "character_name": "Hero",
                  "create_date": "2026-01-01 00:00:00", "chat_metadata": {}}
        first = {"name": "Hero", "is_user": False, "is_system": False,
                 "send_date": "2026-01-01 00:00:00",
                 "mes": "Hello from synthetic ST!", "extra": {}}
        (profile / "chats" / "Hero" / "test.jsonl").write_text(
            json.dumps(header) + "\n" + json.dumps(first) + "\n", encoding="utf-8")
        settings = {
            "firstRun": False, "user_avatar": "user.png", "username": "User",
            "active_character": "Hero.png", "main_api": "openai",
            "proxies": [], "selected_proxy": None, "max_context": 8192,
            "power_user": {"personas": {}, "name": "User"},
            "oai_settings": {"chat_completion_source": "custom",
                             "custom_url": provider_url, "custom_model": "st-sim-model",
                             "stream_openai": False, "openai_max_context": 8192,
                             "openai_max_tokens": 512, "max_context_unlocked": True},
            "extension_settings": {"disabledExtensions": []},
        }
        (profile / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        config = root / "config.yaml"
        config.write_text(
            "enableServerPlugins: false\nenableUserAccounts: false\n"
            "extensions:\n  enabled: false\n  autoUpdate: false\n"
            "  models:\n    autoDownload: false\n"
            "enableDownloadableTokenizers: false\nskipContentCheck: true\n",
            encoding="utf-8")
        st_port, cdp_port = _port(), _port()
        st_url = "http://127.0.0.1:%d" % st_port
        cdp_url = "http://127.0.0.1:%d" % cdp_port
        server_log = (root / "server.log").open("wb")
        browser_log = (root / "browser.log").open("wb")
        st_process = subprocess.Popen(
            [args.node, str(st_dir / "server.js"), "--configPath", str(config),
             "--dataRoot", str(root / "data"), "--port", str(st_port),
             "--listen=false", "--enableIPv4", "true", "--enableIPv6", "false",
             "--browserLaunchEnabled=false"],
            cwd=st_dir, stdout=server_log, stderr=subprocess.STDOUT)
        browser = None
        try:
            _wait_http(st_url + "/csrf-token", st_process)
            browser = subprocess.Popen(
                [str(args.chrome), "--headless=new",
                 "--remote-debugging-port=%d" % cdp_port,
                 "--user-data-dir=%s" % (root / "chrome"),
                 "--disable-background-networking", "--disable-component-update",
                 "--no-first-run", "about:blank"],
                stdout=browser_log, stderr=subprocess.STDOUT)
            _wait_http(cdp_url + "/json/version", browser, timeout=30)
            driver = CdpSillyTavernDriver(st_url, cdp_url, timeout=30)
            try:
                assert driver.health()["available"]
                assert driver.list_sessions()[0]["chat"] == "test"
                opened = driver.open_session("Hero", "test")
                assert opened["history_count"] == 1
                context = driver.prepare_context()
                assert context["format"] == "chat_messages"
                sent = driver.send_message("Hello real ST", "smoke-msg-1")
                assert not sent["already_present"]
                assert driver.send_message("Hello real ST", "smoke-msg-1")["already_present"]
                generated = driver.generate("smoke-gen-1", 30)
                assert generated["status"] == "pending_approval"
                assert provider.calls == 1
                history = driver.read_history(0, 50)
                turn_id = history["messages"][-1]["gateway"]["turn_id"]
                assert driver.approve_turn(turn_id)["already_approved"] is False
                assert driver.approve_turn(turn_id)["already_approved"] is True
                assert driver.read_response("smoke-gen-1", 0)["status"] == "approved"
                driver.close()
                driver = CdpSillyTavernDriver(st_url, cdp_url, timeout=30)
                assert driver.open_session("Hero", "test")["history_count"] == 3
                driver.close()
            finally:
                driver.close()
            print("OK: live SillyTavern CDP smoke passed; provider calls:", provider.calls)
            return 0
        finally:
            _stop(browser)
            _stop(st_process)
            provider.shutdown()
            server_log.close()
            browser_log.close()


if __name__ == "__main__":
    raise SystemExit(main())
