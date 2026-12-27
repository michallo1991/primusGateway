"""Run a saved profile at Windows sign-in, in the current user's session."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from . import paths
from .google_auth import AuthorizationRequired
from .process_lock import LockBusy, process_lock
from .profiles import Profiles, command_args


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WORKER_LOCK = "background-worker"
STOP_FILE = "background.stop"
STATUS_FILE = "background.status"


def worker_args(store, name):
    executable = Path(sys.executable)
    windowless = executable.with_name("pythonw.exe")
    return [str(windowless if windowless.is_file() else executable), "-m",
            "primus_gateway.autostart", "--profiles", str(store.root.resolve()), name]


def _entry(name):
    return "Primus Gateway - " + name


def _read_registration(name):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _entry(name))
            return value
    except FileNotFoundError:
        return None


def registered(store, name):
    return _read_registration(name) == subprocess.list2cmdline(worker_args(store, name))


def enable(store, name):
    import winreg

    profile = store.load(name)
    command = subprocess.list2cmdline(worker_args(store, name))
    if len(command) >= 260:
        raise ValueError("The Windows sign-in command is too long. Use a shorter installation path.")
    existing = _read_registration(name)
    if existing is not None and existing != command:
        raise ValueError("This profile name is already registered by another installation.")
    folder = store.runtime(profile["name"])
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, _entry(name), 0, winreg.REG_SZ, command)
    (folder / STOP_FILE).unlink(missing_ok=True)


def disable(store, name):
    import winreg

    if registered(store, name):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _entry(name))
        (store.runtime(name) / STOP_FILE).touch()


def launch(store, name, *, reconnect=False):
    args = worker_args(store, name)
    if reconnect:
        args.append("--reconnect")
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)


def read_status(store, name):
    folder = store.root / "runtime" / name
    try:
        status = (folder / STATUS_FILE).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "stopped"
    if status in {"starting", "connecting_google", "online", "retrying"}:
        try:
            with process_lock(WORKER_LOCK, root=folder):
                return "stopped"
        except LockBusy:
            pass
    return status


def _needs_consent(error):
    try:
        from google.auth.exceptions import RefreshError
        refresh_errors = (RefreshError,)
    except ImportError:
        refresh_errors = ()

    while error is not None:
        if isinstance(error, AuthorizationRequired):
            return True
        if isinstance(error, refresh_errors) and "invalid_grant" in str(error).lower():
            return True
        if getattr(getattr(error, "response", None), "status_code", None) == 401:
            return True
        # The Docs transport wraps HTTP failures with a user-facing hint.
        error = error.__context__
    return False


def run(store, name, *, reconnect=False):
    from .__main__ import main as gateway_main

    folder = store.runtime(name)
    stop_file = folder / STOP_FILE
    status_file = folder / STATUS_FILE

    def set_status(status):
        temporary = status_file.with_suffix(".tmp")
        temporary.write_text(status + "\n", encoding="utf-8")
        temporary.replace(status_file)
        if sys.stdout is not None:
            print(status, flush=True)

    def report(line):
        if line.startswith("ONLINE"):
            set_status("online")
        elif line.startswith(("TRANSPORT", "JOURNAL")):
            set_status("retrying")

    try:
        with process_lock(WORKER_LOCK, root=folder):
            if stop_file.exists():
                set_status("stopped")
                return 0
            profile = None
            try:
                profile = store.load(name)
                set_status("connecting_google" if reconnect else "starting")
                gateway_main([*command_args(profile, folder), "--stop-file", str(stop_file)],
                             report=report, reconnect=reconnect)
            except LockBusy:
                set_status("mailbox_busy")
                return 1
            except (Exception, SystemExit) as exc:
                consent = profile is not None and profile["auth"] == "oauth" and _needs_consent(exc)
                set_status("auth_required" if consent else "error")
                return 1
            set_status("stopped")
            return 0
    except LockBusy:
        return 0  # The existing background worker owns its status and stop signal.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, default=paths.desktop())
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--reconnect", action="store_true", help="Open Google consent now")
    action.add_argument("--enable", action="store_true", help="Start in the background now and at Windows sign-in")
    action.add_argument("--disable", action="store_true", help="Stop the background worker and disable autostart")
    parser.add_argument("profile")
    args = parser.parse_args(argv)
    if args.profiles.name == "desktop":
        os.environ[paths.ENV_HOME] = str(args.profiles.resolve().parent)
    store = Profiles(args.profiles)
    if args.enable or args.disable:
        if os.name != "nt":
            parser.error("Sign-in startup is available on Windows")
        try:
            if args.enable:
                enable(store, args.profile)
                launch(store, args.profile)
            else:
                disable(store, args.profile)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        return
    raise SystemExit(run(store, args.profile, reconnect=args.reconnect))


if __name__ == "__main__":
    main()
