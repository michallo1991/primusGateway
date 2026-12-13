"""Local, exact-name tool policy and optional human confirmation.

The policy can only restrict tools already enabled and marked read-only.
No request can set policy or grant approval. A local GUI approval is
bound to this invocation and is never reusable or persisted.
"""
import json
import re

TOOL = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
MODES = frozenset(("allow", "ask", "deny"))


def validate_policy(value):
    if value is None:
        return None  # legacy explicit plugin opt-in; no additional restriction
    if (not isinstance(value, dict) or len(value) > 500 or
            any(not isinstance(name, str) or len(name) > 200 or not TOOL.fullmatch(name)
                or not isinstance(mode, str) or mode not in MODES
                for name, mode in value.items())):
        raise ValueError("invalid tool policy")
    return dict(value)


def parse_policy(raw):
    from .core import unique
    if len(raw) > 64000:
        raise ValueError("tool policy too large")
    result = validate_policy(json.loads(raw, object_pairs_hook=unique))
    if result is None:
        raise ValueError("explicit policy must be an object")
    return result


def confirm_locally(tool, arguments, *, stop=None, timeout=60):
    """Show exact validated arguments in a local window, deny on timeout/close.

    This function is called only by a locally configured worker. Import Tk
    lazily so headless servers can use allow/deny without GUI libraries.
    """
    if stop and stop():
        return False
    root = None
    approved = False
    try:
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText
        root = tk.Tk()
        root.title("Primus Gateway — local approval")
        root.geometry("720x480")
        root.attributes("-topmost", True)
        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Allow this single read-only invocation?", font=("TkDefaultFont", 14, "bold")).pack(anchor="w")
        ttk.Label(frame, text=tool, wraplength=650).pack(anchor="w", pady=6)
        ttk.Label(frame, text="Arguments below are untrusted request data. Review before approving.").pack(anchor="w")
        view = ScrolledText(frame, wrap="word")
        view.pack(fill="both", expand=True, pady=8)
        view.insert("1.0", json.dumps(arguments, ensure_ascii=True, indent=2, sort_keys=True))
        view.configure(state="disabled")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")

        def allow():
            nonlocal approved
            approved = not (stop and stop())
            root.quit()

        def watch_stop():
            if stop and stop():
                root.quit()
            else:
                root.after(250, watch_stop)

        ttk.Button(buttons, text="Deny", command=root.quit).pack(side="right", padx=4)
        ttk.Button(buttons, text="Allow once", command=allow).pack(side="right", padx=4)
        root.protocol("WM_DELETE_WINDOW", root.quit)
        root.after(int(timeout * 1000), root.quit)
        root.after(250, watch_stop)
        root.mainloop()
    except Exception:
        return False
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
    return approved
