"""Explicitly selected installed plugin discovery through Python entry points."""
from importlib.metadata import entry_points
import re

GROUP = "primus_gateway.plugins"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def discover_plugins():
    """Return installed plugin entry points without importing plugin code."""
    return {item.name: item for item in entry_points(group=GROUP)
            if isinstance(item.name, str) and NAME.fullmatch(item.name)}


def load_plugins(registry, names, *, available=None):
    """Load only plugins explicitly named by the local operator."""
    if len(names) != len(set(names)) or any(not isinstance(name, str) or not NAME.fullmatch(name)
                                             for name in names):
        raise ValueError("invalid or duplicate plugin selection")
    available = discover_plugins() if available is None else available
    for name in names:
        entry = available.get(name)
        if entry is None:
            raise ValueError("plugin is not installed: " + name)
        register = entry.load()
        if not callable(register):
            raise ValueError("plugin entry point must be a register(registry) function")
        register(registry)
