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
from tkinter import ttk, filedialog, messagebox, simpledialog
import webbrowser

from . import autostart
from .profiles import Profiles, DEFAULT, validate_profile, command_args
from .plugins import discover_plugins
from .google_sheets import spreadsheet_id
from .process_lock import process_lock
from .worktrees import list_worktrees
from .tool_inventory import PolicyEditor, adapter_args
from .mcp_config import combined_servers, validate_servers, import_config
from .mcp_secrets import CredentialStore


class MCPDialog(simpledialog.Dialog):
    def __init__(self, parent, server):
        self.server = server
        super().__init__(parent, "MCP server")

    def body(self, master):
        ttk.Label(master, text="Server label").pack(anchor="w")
        self.name = ttk.Entry(master, width=60)
        self.name.pack(fill="x")
        self.name.insert(0, self.server["name"])
        ttk.Label(master, text="Transport").pack(anchor="w", pady=(8, 0))
        self.transport = tk.StringVar(value="http" if "url" in self.server else "stdio")
        ttk.Combobox(master, textvariable=self.transport, values=("stdio", "http"), state="readonly").pack(fill="x")
        ttk.Label(master, text="Executable (stdio) or endpoint URL (HTTP)").pack(anchor="w", pady=(8, 0))
        row = ttk.Frame(master)
        row.pack(fill="x")
        self.executable = ttk.Entry(row, width=54)
        self.executable.pack(side="left", fill="x", expand=True)
        self.executable.insert(0, self.server.get("command", self.server.get("url", "")))
        ttk.Button(row, text="Browse…", command=self.browse).pack(side="left")
        ttk.Label(master, text="Arguments — one per line; do not enter secrets").pack(anchor="w", pady=(8, 0))
        self.arguments = tk.Text(master, height=7, width=64)
        self.arguments.pack(fill="both", expand=True)
        self.arguments.insert("1.0", "\n".join(self.server.get("args", [])))
        return self.name

    def browse(self):
        value = filedialog.askopenfilename(parent=self)
        if value:
            self.executable.delete(0, "end")
            self.executable.insert(0, value)

    def validate(self):
        try:
            name, address = self.name.get().strip(), self.executable.get().strip()
            args = self.arguments.get("1.0", "end-1c").splitlines()
            if self.transport.get() == "http":
                if args:
                    raise ValueError("HTTP servers do not accept command arguments")
                candidate = dict(name=name, url=address)
                if (name, address) == (self.server["name"], self.server.get("url")) and "credential_ref" in self.server:
                    candidate["credential_ref"] = self.server["credential_ref"]
            else:
                candidate = dict(name=name, command=address, args=args)
            self.candidate = validate_servers([candidate])[0]
            return True
        except ValueError as exc:
            messagebox.showerror("MCP server", str(exc), parent=self)
            return False

    def apply(self):
        self.result = self.candidate


class Panel:
    def __init__(self, root, store):
        self.root, self.store = root, store
        self.events = queue.Queue()
        self.running = False
        self.scanning = False
        self.policy_editor = PolicyEditor({})
        self.mcp_primary = None
        self.mcp_extras = []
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
        mcp_tab = ttk.Frame(tabs, padding=12)
        advanced = ttk.Frame(tabs, padding=12)
        diagnostic = ttk.Frame(tabs, padding=12)
        for tab, label in [(general, "Connection"), (tools, "Tools & permissions"),
                           (mcp_tab, "MCP"), (policy_tab, "Tool policy"), (advanced, "Advanced"), (diagnostic, "Log")]:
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
        self.worktree_field(tools)
        self.allow = self.lines(tools, "Allowed committed paths — one pattern per line")
        self.plugins = self.lines(tools, "Enabled installed plugins — one name per line", height=3)
        ttk.Label(tools, text="Installed: " + (", ".join(sorted(discover_plugins())) or "none"),
                  wraplength=680).pack(anchor="w", pady=4)
        self.policy_status = tk.StringVar()
        ttk.Label(policy_tab, textvariable=self.policy_status, wraplength=680).pack(anchor="w", pady=4)
        toolbar = ttk.Frame(policy_tab)
        toolbar.pack(fill="x", pady=4)
        self.scan_button = ttk.Button(toolbar, text="Discover tools", command=self.scan_tools)
        self.scan_button.pack(side="left")
        self.restrict_button = ttk.Button(toolbar, text="Restrict all", command=self.restrict_tools)
        self.restrict_button.pack(side="left", padx=4)
        self.legacy_button = ttk.Button(toolbar, text="Legacy access", command=self.legacy_tools)
        self.legacy_button.pack(side="left")
        tree_frame = ttk.Frame(policy_tab)
        tree_frame.pack(fill="both", expand=True, pady=4)
        self.tool_tree = ttk.Treeview(tree_frame, columns=("state", "effective", "saved"), show="tree headings", selectmode="browse", height=7)
        for column, heading, width in [("#0", "Tool", 240), ("state", "Availability", 120),
                                       ("effective", "Effective", 85), ("saved", "Saved rule", 85)]:
            self.tool_tree.heading(column, text=heading)
            self.tool_tree.column(column, width=width, minwidth=65)
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tool_tree.yview)
        self.tool_tree.configure(yscrollcommand=scroll.set)
        self.tool_tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        controls = ttk.Frame(policy_tab)
        controls.pack(fill="x", pady=4)
        ttk.Label(controls, text="Selected tool:").pack(side="left")
        self.mode = tk.StringVar(value="deny")
        self.mode_choice = ttk.Combobox(controls, textvariable=self.mode, values=("allow", "ask", "deny"), state="readonly", width=10)
        self.mode_choice.pack(side="left", padx=6)
        self.apply_mode = ttk.Button(controls, text="Apply", command=self.change_tool_mode)
        self.apply_mode.pack(side="left")
        self.tool_tree.bind("<<TreeviewSelect>>", self.select_tool)
        self.editors.extend([(self.scan_button, "normal"), (self.restrict_button, "normal"),
                             (self.legacy_button, "normal"), (self.mode_choice, "readonly"), (self.apply_mode, "normal")])
        ttk.Label(policy_tab, text="Discovery starts configured trusted adapters, not tool calls. "
                  "New tools are denied in explicit mode. Write tools stay blocked. "
                  "Changing permissions requires a new profile and private mailbox.",
                  wraplength=680).pack(anchor="w", pady=4)
        ttk.Label(mcp_tab, text="MCP servers (stdio / Streamable HTTP)", font=("TkDefaultFont", 14, "bold")).pack(anchor="w")
        ttk.Label(mcp_tab, text="Add trusted executables or endpoint URLs, or import a compatible JSON configuration. "
                  "Import does not run servers. Up to six per profile. No secrets in command arguments.",
                  wraplength=680).pack(anchor="w", pady=6)
        self.mcp_tree = ttk.Treeview(mcp_tab, columns=("command", "auth"), show="tree headings", selectmode="browse", height=8)
        self.mcp_tree.heading("#0", text="Server")
        self.mcp_tree.heading("command", text="Executable / endpoint")
        self.mcp_tree.column("#0", width=150)
        self.mcp_tree.column("command", width=400)
        self.mcp_tree.heading("auth", text="Auth")
        self.mcp_tree.column("auth", width=80)
        self.mcp_tree.pack(fill="both", expand=True, pady=4)
        mcp_buttons = ttk.Frame(mcp_tab)
        mcp_buttons.pack(fill="x", pady=5)
        for label, callback in [("Add", self.add_mcp), ("Edit", self.edit_mcp),
                                ("Remove", self.remove_mcp), ("Import JSON…", self.import_mcp),
                                ("Set token…", self.set_mcp_token), ("Detach token", self.detach_mcp_token)]:
            button = ttk.Button(mcp_buttons, text=label, command=callback)
            button.pack(side="left", padx=3)
            self.editors.append((button, "normal"))
        ttk.Label(mcp_tab, text="Local executables run with OS permissions; remote servers receive tool arguments. "
                  "HTTP requires loopback or HTTPS. Authentication, environment and custom working directories are not imported. Review tool permissions.",
                  wraplength=680).pack(anchor="w", pady=4)
        for key, text in [("compact", "Compact Unicode responses (experimental)"),
                          ("idle_fast", "Metadata-only idle polling (experimental)")]:
            widget = ttk.Checkbutton(advanced, text=text, variable=self.vars[key])
            widget.pack(anchor="w", pady=3)
            self.editors.append((widget, "normal"))
        ttk.Label(advanced, text="MCP read-only annotations are advisory. Plugins and MCP servers run "
                  "with your local OS permissions. Do not enter secrets in command arguments.",
                  wraplength=680).pack(anchor="w", pady=6)
        if os.name == "nt":
            background = ttk.LabelFrame(advanced, text="Windows background worker", padding=8)
            background.pack(fill="x", pady=6)
            self.background_status = tk.StringVar(value="Select a saved profile")
            ttk.Label(background, textvariable=self.background_status).pack(anchor="w")
            actions = ttk.Frame(background)
            actions.pack(fill="x", pady=(6, 0))
            self.enable_background = ttk.Button(actions, text="Start at sign-in", command=self.start_at_sign_in)
            self.disable_background = ttk.Button(actions, text="Disable autostart", command=self.stop_at_sign_in)
            self.resume_background = ttk.Button(actions, text="Start now", command=self.start_background)
            self.reconnect_background = ttk.Button(actions, text="Reconnect Google",
                                                   command=lambda: self.start_background(reconnect=True))
            for button in (self.enable_background, self.disable_background,
                           self.resume_background, self.reconnect_background):
                button.pack(side="left", padx=(0, 4))
            self.refresh_background()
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
        self.refresh_tools()
        self.refresh_mcp()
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

    def worktree_field(self, parent):
        ttk.Label(parent, text="Worktree served by this gateway (empty = repository folder)").pack(anchor="w")
        choices = {}

        def refresh():
            choices.clear()
            choices["(repository folder)"] = ""
            repo = self.vars["repo"].get().strip()
            if repo:
                try:
                    for row in list_worktrees(Path(repo).expanduser()):
                        choices[(row["branch"] or "detached") + " — " + row["path"]] = row["path"]
                except (ValueError, OSError):
                    self.status.set("Could not list worktrees — check the repository folder")
            widget.configure(values=list(choices))

        def choose(_event):
            self.vars["worktree"].set(choices.get(widget.get(), ""))

        widget = ttk.Combobox(parent, textvariable=self.vars["worktree"], state="readonly", postcommand=refresh)
        widget.pack(fill="x", pady=(2, 7))
        widget.bind("<<ComboboxSelected>>", choose)
        self.editors.append((widget, "readonly"))
        # Another repository invalidates the selected worktree. Loading a profile
        # sets "repo" before "worktree", so the saved choice survives.
        self.vars["repo"].trace_add("write", lambda *_: self.vars["worktree"].set(""))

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
        for key in ("allow", "plugins"):
            value[key] = [line for line in getattr(self, key).get("1.0", "end-1c").splitlines() if line.strip()]
        primary = self.mcp_primary
        value.update(mcp_command=primary["command"] if primary else "",
                     mcp_name=primary["name"] if primary else value["mcp_name"],
                     mcp_args=list(primary["args"]) if primary else [],
                     mcp_servers=validate_servers(self.mcp_extras))
        policy = self.policy_editor.policy
        value["tool_policy"] = None if policy is None else dict(policy)
        return value

    def fill(self, value):
        for key, var in self.vars.items():
            var.set(value[key])
        for key in ("allow", "plugins"):
            widget = getattr(self, key)
            widget.delete("1.0", "end")
            widget.insert("1.0", "\n".join(value[key]))
        servers = combined_servers(value["mcp_command"], value["mcp_args"], value["mcp_name"], value.get("mcp_servers", []))
        self.mcp_primary = servers[0] if value["mcp_command"] else None
        self.mcp_extras = servers[1:] if self.mcp_primary else servers
        self.policy_editor = PolicyEditor(value.get("tool_policy"))
        self.refresh_tools()
        self.refresh_mcp()

    def refresh_mcp(self):
        self.mcp_tree.delete(*self.mcp_tree.get_children())
        if self.mcp_primary:
            self.mcp_tree.insert("", "end", iid="primary", text=self.mcp_primary["name"],
                                 values=(self.mcp_primary["command"], "—"))
        for index, server in enumerate(self.mcp_extras):
            self.mcp_tree.insert("", "end", iid=str(index), text=server["name"], values=(server.get("url", server.get("command")), "Bearer" if "credential_ref" in server else "none"))

    def change_mcp(self, primary, extras):
        if self.running:
            return False
        servers = validate_servers(([primary] if primary else []) + extras)
        if primary == self.mcp_primary and extras == self.mcp_extras:
            return True
        if not messagebox.askyesno("Change MCP configuration",
            "Changing servers clears saved MCP grants and discovery. Legacy access becomes explicit deny-all. "
            "Existing mailbox bindings cannot be changed; use a new profile and private mailbox. Continue?"):
            return False
        self.mcp_primary = servers[0] if primary else None
        self.mcp_extras = servers[1:] if primary else servers
        policy = {k: v for k, v in (self.policy_editor.policy or {}).items() if not k.startswith("mcp_")}
        self.policy_editor = PolicyEditor(policy)
        self.refresh_tools()
        self.refresh_mcp()
        self.status.set("MCP configuration edited — discover and review tools")
        return True

    def add_mcp(self):
        if self.running:
            return
        dialog = MCPDialog(self.root, dict(name="", command="", args=[]))
        if dialog.result:
            try:
                self.change_mcp(self.mcp_primary, [*self.mcp_extras, dialog.result])
            except ValueError as exc:
                messagebox.showerror("MCP server", str(exc))

    def edit_mcp(self):
        chosen = self.mcp_tree.selection()
        if self.running or not chosen:
            return
        key = chosen[0]
        server = self.mcp_primary if key == "primary" else self.mcp_extras[int(key)]
        if any("\n" in arg or "\r" in arg for arg in server.get("args", [])):
            messagebox.showerror("MCP server", "This server has multiline arguments; edit the local configuration externally.")
            return
        dialog = MCPDialog(self.root, server)
        if dialog.result:
            try:
                extras = list(self.mcp_extras)
                if key == "primary":
                    if "url" in dialog.result:
                        self.change_mcp(None, [dialog.result, *extras])
                    else:
                        self.change_mcp(dialog.result, extras)
                else:
                    extras[int(key)] = dialog.result
                    self.change_mcp(self.mcp_primary, extras)
            except ValueError as exc:
                messagebox.showerror("MCP server", str(exc))

    def remove_mcp(self):
        chosen = self.mcp_tree.selection()
        if self.running or not chosen:
            return
        key = chosen[0]
        extras = list(self.mcp_extras)
        if key == "primary":
            self.change_mcp(None, extras)
        else:
            del extras[int(key)]
            self.change_mcp(self.mcp_primary, extras)

    def selected_http(self):
        chosen = self.mcp_tree.selection()
        if self.running or not chosen or chosen[0] == "primary":
            return None
        index = int(chosen[0])
        server = self.mcp_extras[index]
        if "url" not in server:
            return None
        return index, server

    def set_mcp_token(self):
        chosen = self.selected_http()
        if chosen is None:
            messagebox.showinfo("MCP authentication", "Select an HTTPS server.")
            return
        index, server = chosen
        if not server["url"].startswith("https://"):
            messagebox.showerror("MCP authentication", "Bearer credentials require HTTPS.")
            return
        if not messagebox.askyesno("MCP authentication",
                "Store a new token in the system credential store for " + server["name"] + "?\n"
                "A new credential reference requires a new profile and private mailbox. "
                "The old reference is not revoked."):
            return
        token = simpledialog.askstring("Bearer token", "Token for " + server["name"], show="*", parent=self.root)
        if token is None:
            return
        store, reference = None, None
        attached = False
        try:
            store = CredentialStore()
            reference = store.create(server["name"], server["url"], token)
            extras = list(self.mcp_extras)
            extras[index] = dict(server, credential_ref=reference)
            attached = self.change_mcp(self.mcp_primary, extras)
            if attached:
                self.status.set("Credential stored — save a new profile and discover tools")
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror("MCP authentication", str(exc))
        finally:
            token = None
            if store is not None and reference and not attached:
                try:
                    store.delete(server["name"], server["url"], reference)
                except RuntimeError:
                    messagebox.showwarning("MCP authentication", "Unused reference remains in the OS credential store.")

    def detach_mcp_token(self):
        chosen = self.selected_http()
        if chosen is None or "credential_ref" not in chosen[1]:
            return
        index, server = chosen
        if not messagebox.askyesno("MCP authentication", "Detach this credential from the edited profile? "
                                  "The OS credential remains available to other profiles."):
            return
        extras = list(self.mcp_extras)
        extras[index] = {key: value for key, value in server.items() if key != "credential_ref"}
        self.change_mcp(self.mcp_primary, extras)

    def import_mcp(self):
        if self.running:
            return
        path = filedialog.askopenfilename(filetypes=[("JSON configuration", "*.json"), ("All files", "*")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8-sig") as file:
                servers, skipped = import_config(file.read(256001))
            if not servers:
                raise ValueError("No compatible MCP servers. Entries with authentication, environment or unsupported fields are skipped.")
            preview = "\n".join(server["name"] + ": " + server.get("url", server.get("command", "")) for server in servers)
            if skipped:
                preview += "\nSkipped unsupported entries: " + ", ".join(skipped)
            if messagebox.askyesno("Import MCP configuration", "Review trusted executables and endpoints before importing:\n" + preview + "\nImport these servers?"):
                self.change_mcp(self.mcp_primary, [*self.mcp_extras, *servers])
        except (ValueError, OSError, RecursionError) as exc:
            messagebox.showerror("MCP import", str(exc))

    def refresh_tools(self):
        tree = self.tool_tree
        chosen = tree.selection()
        tree.delete(*tree.get_children())
        for name, state, effective, saved in self.policy_editor.rows():
            tree.insert("", "end", iid=name, text=name, values=(state, effective, saved))
        if chosen and tree.exists(chosen[0]):
            tree.selection_set(chosen[0])
        mode = "Legacy read-only access" if self.policy_editor.policy is None else "Explicit policy — unlisted tools denied"
        suffix = " | Discovery snapshot — refresh after changing adapters" if self.policy_editor.source is not None else " | Discover tools to inspect available permissions"
        self.policy_status.set(mode + suffix)
        self.select_tool()

    def select_tool(self, _event=None):
        chosen = self.tool_tree.selection()
        if chosen:
            self.mode.set(self.tool_tree.item(chosen[0], "values")[1])

    def restrict_tools(self):
        if self.running:
            return
        if messagebox.askyesno("Restrict tools", "Deny every tool until you explicitly grant access?"):
            self.policy_editor.policy = {}
            self.refresh_tools()

    def legacy_tools(self):
        if self.running or self.policy_editor.policy is None:
            return
        if messagebox.askyesno("Legacy access", "Allow every enabled read-only tool, including newly discovered tools?"):
            self.policy_editor.policy = None
            self.refresh_tools()

    def discovery_source(self):
        value = self.form()
        name = value["name"].strip().lower()
        from .profiles import NAME
        import re
        if not NAME.fullmatch(name) or re.fullmatch(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])", name):
            raise ValueError("enter a valid profile name before discovery")
        if value["repo"]:
            value["repo"] = str(Path(value["repo"]).expanduser().resolve(strict=True))
        return (name, *adapter_args(value))

    def change_tool_mode(self):
        if self.running or not self.tool_tree.selection():
            return
        try:
            self.policy_editor.set_mode(self.tool_tree.selection()[0], self.mode.get(), self.discovery_source())
            self.refresh_tools()
        except (ValueError, OSError) as exc:
            messagebox.showerror("Tool policy", str(exc))

    def scan_tools(self):
        if self.running:
            return
        try:
            source = self.discovery_source()
            folder = self.store.runtime(source[0])
        except (ValueError, OSError) as exc:
            messagebox.showerror("Discovery", str(exc))
            return
        if not messagebox.askyesno("Discover tools", "Start configured trusted plugins and connect to MCP endpoints for discovery? Remote servers receive initialization and tool-list requests. No Google credentials or tool calls are sent by the gateway."):
            return
        self.scanning = True
        self.set_running(True)
        self.stop_button.configure(state="disabled")
        self.status.set("Discovering local tools…")

        def worker():
            try:
                result = subprocess.run([sys.executable, "-u", "-m", "primus_gateway", "--list-tools-json", *source[1:]],
                    cwd=folder, env=dict(os.environ, PYTHONUTF8="1"), stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, encoding="utf-8", timeout=150, check=True)
                self.events.put(("discovery", source, result.stdout, None))
            except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
                self.events.put(("discovery", source, None, type(exc).__name__))
        threading.Thread(target=worker, daemon=True).start()

    def new(self):
        if not self.running:
            self.fill(dict(DEFAULT, tool_policy={}))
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

    def refresh_background(self):
        name = self.profile_choice.get()
        available = bool(name) and name in self.store.list()
        try:
            enabled = available and autostart.registered(self.store, name)
            status = autostart.read_status(self.store, name) if enabled else "stopped"
        except OSError:
            self.background_status.set("Could not read Windows autostart status")
            enabled, available, status = False, False, "stopped"
        else:
            message = {
                "starting": "Starting · waiting for the first mailbox read",
                "connecting_google": "Waiting for Google consent in your browser",
                "online": "Online · mailbox read succeeded",
                "retrying": "Temporarily offline · retrying automatically",
                "auth_required": "Google authorization required · select Reconnect Google",
                "mailbox_busy": "Another worker owns the mailbox · stop it, then select Start now",
                "error": "Could not start · run the profile in the panel to inspect the log",
            }.get(status, "Autostart enabled · worker stopped" if enabled else "Autostart disabled")
            self.background_status.set(message if available else "Select a saved profile")
        idle = status not in {"starting", "connecting_google", "online", "retrying"}
        for button, ready in ((self.enable_background, available and not enabled),
                              (self.disable_background, enabled),
                              (self.resume_background, enabled and idle and status != "auth_required"),
                              (self.reconnect_background, enabled and status == "auth_required")):
            button.configure(state="normal" if ready and not self.running else "disabled")
        self.root.after(1000, self.refresh_background)

    def start_at_sign_in(self):
        name = self.profile_choice.get()
        try:
            profile = self.store.load(name)
            if not self.confirm_permissions(profile, "Start this saved profile in the background at Windows sign-in?"):
                return
            autostart.enable(self.store, name)
            autostart.launch(self.store, name)
        except (ValueError, OSError) as exc:
            messagebox.showerror("Windows autostart", str(exc))

    def stop_at_sign_in(self):
        try:
            autostart.disable(self.store, self.profile_choice.get())
        except (ValueError, OSError) as exc:
            messagebox.showerror("Windows autostart", str(exc))

    def start_background(self, *, reconnect=False):
        name = self.profile_choice.get()
        try:
            if autostart.registered(self.store, name):
                autostart.launch(self.store, name, reconnect=reconnect)
        except (ValueError, OSError) as exc:
            messagebox.showerror("Windows background worker", str(exc))

    def confirm_permissions(self, profile, prompt):
        servers = combined_servers(profile["mcp_command"], profile["mcp_args"],
                                   profile["mcp_name"], profile["mcp_servers"])
        return messagebox.askyesno("Confirm permissions",
            "Only use a private mailbox. Every editor can issue requests.\n"
            "Selected Git paths: " + (", ".join(profile["allow"]) or "none") +
            ("\nWorktree: " + profile["worktree"] if profile["worktree"] else "") +
            "\nPlugins: " + (", ".join(profile["plugins"]) or "none") +
            "\nMCP: " + (", ".join(server["name"] + ": " + server.get("url", server.get("command", ""))
                                  for server in servers) or "disabled") +
            "\nTool policy: " + ("legacy read-only" if profile["tool_policy"] is None
                                 else json.dumps(profile["tool_policy"], sort_keys=True)) + "\n" + prompt)

    def start(self, creating=False):
        if self.running:
            return
        try:
            p = validate_profile(self.form(), creating=creating)
            if creating and p["name"] in self.store.list():
                raise ValueError("use a new profile name for a new mailbox")
            if not self.confirm_permissions(p, "Continue with these local permissions?"):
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
                if event[0] == "discovery":
                    _, source, raw, error = event
                    self.scanning = False
                    self.set_running(False)
                    try:
                        if error:
                            raise ValueError("Discovery failed: " + error)
                        self.policy_editor.scan(raw, source)
                        self.refresh_tools()
                        self.status.set("Discovery complete — " + str(len(self.policy_editor.found)) + " tools")
                    except (ValueError, RecursionError) as exc:
                        self.policy_editor.found = {}
                        self.policy_editor.source = None
                        self.refresh_tools()
                        self.status.set("Discovery failed — no new permissions granted")
                        messagebox.showerror("Discovery", str(exc))
                    continue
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
        if self.scanning:
            messagebox.showinfo("Discovery", "Local discovery is still running.")
            return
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
