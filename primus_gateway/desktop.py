"""Standalone Tk desktop panel. The existing CLI remains the worker."""
import os
import json
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import webbrowser

from .profiles import Profiles, DEFAULT, validate_profile, command_args
from .plugins import discover_plugins
from .google_sheets import spreadsheet_id
from .process_lock import process_lock
from .policy import parse_policy


class Panel:
    def __init__(self, root, store):
        self.root, self.store = root, store
        self.events = queue.Queue()
        self.running = False
        self.stop_file = None
        self.closing = False
        self.current = None
        self.vars = {key: (tk.BooleanVar(value=value) if isinstance(value, bool)
                          else tk.StringVar(value=value))
                     for key, value in DEFAULT.items() if not isinstance(value, list) and key != "tool_policy"}
        self.status = tk.StringVar(value="Stopped")
        self.profile_choice = tk.StringVar()
        root.title("Primus Gateway")
        root.geometry("840x650")
        root.minsize(720, 550)
        root.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(root, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Primus Gateway", font=("TkDefaultFont", 20, "bold")).pack(anchor="w")
        ttk.Label(body, textvariable=self.status).pack(anchor="w", pady=6)
        top = ttk.Frame(body)
        top.pack(fill="x", pady=5)
        self.profiles = ttk.Combobox(top, state="readonly", textvariable=self.profile_choice)
        self.profiles.pack(side="left", fill="x", expand=True)
        self.load_button = ttk.Button(top, text="Load", command=self.load)
        self.load_button.pack(side="left", padx=4)
        self.new_button = ttk.Button(top, text="New profile", command=self.new)
        self.new_button.pack(side="left")
        tabs = ttk.Notebook(body)
        tabs.pack(fill="both", expand=True, pady=8)
        general = ttk.Frame(tabs, padding=12)
        tools = ttk.Frame(tabs, padding=12)
        policy_tab = ttk.Frame(tabs, padding=12)
        advanced = ttk.Frame(tabs, padding=12)
        diagnostic = ttk.Frame(tabs, padding=12)
        for tab, label in [(general, "Connection"), (tools, "Tools & permissions"),
                           (policy_tab, "Tool policy"), (advanced, "Advanced"), (diagnostic, "Log")]:
            tabs.add(tab, text=label)
        self.tabs, self.diagnostic = tabs, diagnostic
        self.editors = []
        self.field(general, "Profile name", "name")
        self.field(general, "Transport", "transport", choices=("sheets", "docs"))
        self.field(general, "Mailbox URL or ID", "mailbox")
        self.field(general, "Authentication", "auth", choices=("oauth", "service"))
        self.field(general, "Credential JSON path", "credential", browse="file")
        ttk.Label(general, text="For a fresh Sheets mailbox, select OAuth and leave the mailbox empty.\n"
                  "Use a new private mailbox when changing exposed tools or permissions.",
                  wraplength=680).pack(anchor="w", pady=8)
        self.create = ttk.Button(general, text="Create private Sheets mailbox", command=lambda: self.start(True))
        self.create.pack(anchor="w")
        self.field(tools, "Git repository (optional)", "repo", browse="directory")
        self.allow = self.lines(tools, "Allowed committed paths — one pattern per line")
        self.plugins = self.lines(tools, "Enabled installed plugins — one name per line", height=3)
        ttk.Label(tools, text="Installed: " + (", ".join(sorted(discover_plugins())) or "none"),
                  wraplength=680).pack(anchor="w", pady=4)
        ttk.Label(policy_tab, text="Explicit tool policy", font=("TkDefaultFont", 14, "bold")).pack(anchor="w")
        ttk.Label(policy_tab, text="Leave blank to keep legacy access to explicitly enabled read-only tools. "
                  "Enter a JSON object to restrict exact tool names; unlisted tools are denied. "
                  "Ask opens a local approval window for one invocation. Write tools remain disabled.",
                  wraplength=680).pack(anchor="w", pady=6)
        self.tool_policy = self.lines(policy_tab, "Example: {\"git.head\": \"allow\", \"git.read\": \"ask\", \"git.search\": \"deny\"}", height=8)
        ttk.Label(policy_tab, text="{} denies every tool. A permission change requires a new profile and private mailbox. "
                  "To inspect names, use the local CLI --list-tools with the configured adapters.",
                  wraplength=680).pack(anchor="w", pady=6)
        self.field(advanced, "MCP executable (optional, trusted code)", "mcp_command", browse="file")
        self.field(advanced, "MCP server label", "mcp_name")
        self.mcp_args = self.lines(advanced, "MCP arguments — one argument per line", height=4)
        for key, text in [("compact", "Compact Unicode responses (experimental)"),
                          ("idle_fast", "Metadata-only idle polling (experimental)")]:
            widget = ttk.Checkbutton(advanced, text=text, variable=self.vars[key])
            widget.pack(anchor="w", pady=3)
            self.editors.append((widget, "normal"))
        ttk.Label(advanced, text="MCP read-only annotations are advisory. Plugins and MCP servers run "
                  "with your local OS permissions. Do not enter secrets in command arguments.",
                  wraplength=680).pack(anchor="w", pady=6)
        self.log = tk.Text(diagnostic, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True)
        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        self.save_button = ttk.Button(buttons, text="Save profile", command=self.save)
        self.save_button.pack(side="left", padx=4)
        self.start_button = ttk.Button(buttons, text="Start gateway", command=self.start)
        self.start_button.pack(side="left", padx=4)
        self.stop_button = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=4)
        ttk.Button(buttons, text="Open mailbox", command=self.open_mailbox).pack(side="right", padx=4)
        ttk.Button(buttons, text="Copy link", command=self.copy_link).pack(side="right")
        self.reload()
        self.drain()

    def field(self, parent, label, key, *, choices=None, browse=None):
        ttk.Label(parent, text=label).pack(anchor="w")
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(2, 7))
        if choices:
            widget = ttk.Combobox(row, textvariable=self.vars[key], values=choices, state="readonly")
        else:
            widget = ttk.Entry(row, textvariable=self.vars[key])
        widget.pack(side="left", fill="x", expand=True)
        self.editors.append((widget, "readonly" if choices else "normal"))
        if browse:
            def choose():
                value = filedialog.askdirectory() if browse == "directory" else filedialog.askopenfilename()
                if value:
                    self.vars[key].set(value)
            button = ttk.Button(row, text="Browse…", command=choose)
            button.pack(side="left", padx=4)
            self.editors.append((button, "normal"))

    def lines(self, parent, title, height=5):
        ttk.Label(parent, text=title).pack(anchor="w")
        widget = tk.Text(parent, height=height, wrap="none")
        widget.pack(fill="x", pady=4)
        self.editors.append((widget, "normal"))
        return widget

    def reload(self):
        self.profiles.configure(values=self.store.list())

    def form(self):
        value = {key: var.get() for key, var in self.vars.items()}
        for key in ("allow", "plugins", "mcp_args"):
            value[key] = [line for line in getattr(self, key).get("1.0", "end-1c").splitlines() if line.strip()]
        raw = self.tool_policy.get("1.0", "end-1c").strip()
        value["tool_policy"] = parse_policy(raw) if raw else None
        return value

    def fill(self, value):
        for key, var in self.vars.items():
            var.set(value[key])
        for key in ("allow", "plugins", "mcp_args"):
            widget = getattr(self, key)
            widget.delete("1.0", "end")
            widget.insert("1.0", "\n".join(value[key]))
        self.tool_policy.delete("1.0", "end")
        if value.get("tool_policy") is not None:
            self.tool_policy.insert("1.0", json.dumps(value["tool_policy"], indent=2, sort_keys=True))

    def new(self):
        if not self.running:
            self.fill(DEFAULT)
            self.profile_choice.set("")

    def load(self):
        if self.running or not self.profile_choice.get():
            return
        try:
            self.fill(self.store.load(self.profile_choice.get()))
        except (ValueError, OSError) as exc:
            messagebox.showerror("Profile", str(exc))

    def save(self):
        if self.running:
            return None
        try:
            p = self.store.save(self.form())
            self.profile_choice.set(p["name"])
            self.reload()
            self.status.set("Saved — " + p["name"])
            return p
        except (ValueError, OSError) as exc:
            messagebox.showerror("Profile", str(exc))
            return None

    def set_running(self, value):
        self.running = value
        for widget, state in self.editors:
            widget.configure(state="disabled" if value else state)
        for widget in (self.load_button, self.new_button, self.save_button, self.start_button, self.create):
            widget.configure(state="disabled" if value else "normal")
        self.profiles.configure(state="disabled" if value else "readonly")
        self.stop_button.configure(state="normal" if value else "disabled")

    def start(self, creating=False):
        if self.running:
            return
        try:
            p = validate_profile(self.form(), creating=creating)
            if creating and p["name"] in self.store.list():
                raise ValueError("use a new profile name for a new mailbox")
            if not messagebox.askyesno("Confirm permissions",
                "Only use a private mailbox. Every editor can issue requests.\n"
                "Selected Git paths: " + (", ".join(p["allow"]) or "none") +
                "\nPlugins: " + (", ".join(p["plugins"]) or "none") +
                "\nMCP: " + (p["mcp_command"] or "disabled") +
                "\nTool policy: " + ("legacy read-only" if p["tool_policy"] is None else json.dumps(p["tool_policy"], sort_keys=True)) +
                "\nContinue with these local permissions?"):
                return
            if not creating:
                p = self.store.save(p)
                self.reload()
                self.profile_choice.set(p["name"])
            folder = self.store.runtime(p["name"])
            stop = folder / ("stop-" + secrets.token_hex(12))
            args = [sys.executable, "-u", "-m", "primus_gateway",
                    *command_args(p, folder, creating=creating), "--stop-file", str(stop)]
        except (ValueError, OSError) as exc:
            messagebox.showerror("Start", str(exc))
            return
        self.current = p
        self.stop_file = stop
        self.set_running(True)
        self.status.set("Creating mailbox…" if creating else "Starting — " + p["name"])
        self.tabs.select(self.diagnostic)

        def worker():
            link = None
            try:
                env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
                with subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, encoding="utf-8", errors="replace", shell=False) as process:
                    for raw in process.stdout:
                        line = raw.rstrip()
                        if line.startswith("Mailbox: "):
                            link = line.removeprefix("Mailbox: ")
                        if "accounts.google.com" in line:
                            line = "Google OAuth — complete consent in your browser."
                        self.events.put(("line", line))
                    code = process.wait()
            except OSError as exc:
                self.events.put(("line", type(exc).__name__))
                code = 1
            self.events.put(("done", code, creating, link))
        threading.Thread(target=worker, daemon=True).start()

    def append(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 1200:
            self.log.delete("1.0", "200.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def drain(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "line":
                    self.append(event[1])
                    if event[1].startswith("Worker started;") and not self.stop_file.exists():
                        self.status.set("Worker running — " + self.current["name"])
                    continue
                _, code, creating, link = event
                self.stop_file.unlink(missing_ok=True)
                self.set_running(False)
                self.status.set("Stopped" if not code else f"Worker exited ({code}) — inspect log")
                if creating and link:
                    # Even if the later poll failed, preserve the actual created
                    # ID to avoid accidentally creating a duplicate mailbox.
                    try:
                        p = dict(self.current, mailbox=spreadsheet_id(link))
                        self.fill(self.store.save(p))
                        self.reload()
                        self.profile_choice.set(p["name"])
                        self.status.set("Mailbox created — review log, then start gateway")
                    except (ValueError, OSError) as exc:
                        self.append("Created mailbox could not be saved: " + str(exc))
                if self.closing:
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        self.root.after(150, self.drain)

    def stop(self):
        if self.running and self.stop_file:
            self.stop_file.touch()
            self.status.set("Stopping after current operation…")

    def link(self):
        value = self.vars["mailbox"].get()
        if self.vars["transport"].get() == "sheets":
            return "https://docs.google.com/spreadsheets/d/" + spreadsheet_id(value) + "/edit"
        from .google_docs import document_id
        return "https://docs.google.com/document/d/" + document_id(value) + "/edit"

    def open_mailbox(self):
        try:
            webbrowser.open(self.link())
        except ValueError as exc:
            messagebox.showerror("Mailbox", str(exc))

    def copy_link(self):
        try:
            link = self.link()
            self.root.clipboard_clear()
            self.root.clipboard_append(link)
        except ValueError as exc:
            messagebox.showerror("Mailbox", str(exc))

    def close(self):
        if self.running:
            if messagebox.askyesno("Exit", "Stop the gateway and close after the current operation?"):
                self.closing = True
                self.stop()
            return
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        with process_lock("desktop-panel"):
            Panel(root, Profiles())
            root.mainloop()
    except (RuntimeError, OSError, ValueError) as exc:
        messagebox.showerror("Primus Gateway", str(exc))
        root.destroy()


if __name__ == "__main__":
    main()
