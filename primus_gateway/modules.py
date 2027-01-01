"""Common module contract and isolated module lifecycle for Primus Gateway.

The core (``core.py``) knows nothing about Git, SillyTavern, MCP or any other
domain feature.  A module is a named, configured unit that registers its
operations through the normal ``Registry.add`` API.  ``ModuleManager`` adds
only the shared concerns around that registration:

* configuration validation using the existing JSON-Schema subset,
* declared permissions checked against operator grants before registration,
* declared module dependencies and deterministic load order,
* rollback of a failed module's operations without touching other modules,
* a status report exposed through ``system.capabilities`` and the CLI.

A module is not a sandbox: it is trusted local Python code.  Permissions are
an explicit activation gate and an inventory of what the operator enabled,
matching the gateway's existing trusted-plugin model.
"""
import json
import re
from importlib.metadata import entry_points

from .core import (ERROR_CODE, PAGE_TOOL, PROTOCOL_OPERATIONS, ToolError,
                   _check_schema, encode, unique, validate_schema)

MODULE_GROUP = "primus_gateway.modules"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
PERMISSION = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
MAX_MODULES = 64
RESERVED_OPERATIONS = frozenset(PROTOCOL_OPERATIONS) | frozenset({
    PAGE_TOOL, "response.page",
})


class ModuleError(Exception):
    """A module failure with a small machine-readable code."""

    def __init__(self, code="module_failed"):
        if not isinstance(code, str) or not ERROR_CODE.fullmatch(code):
            code = "module_failed"
        self.code = code
        super().__init__(code)


class OperationConflict(ModuleError, ValueError):
    """An operation name already owned by another module or by the core."""

    def __init__(self):
        super().__init__("operation_conflict")


class Module:
    """Base class for a gateway module.

    Subclasses set the class attributes below, override ``configure`` when
    the module needs domain validation or resources, and implement
    ``register(registry)`` using ``registry.add(...)`` exactly like the
    existing adapters.  ``configure`` receives an already schema-validated
    copy of the module configuration; ``close`` releases resources when the
    gateway stops.
    """

    name = ""
    version = "0"
    description = ""
    requires = ()
    permissions = ()
    config_schema = {"type": "object"}

    def __init__(self):
        self.config = None

    def configure(self, config):
        self.config = dict(config)

    def register(self, registry):
        raise NotImplementedError("module must implement register(registry)")

    def close(self):
        pass


def normalize_permissions(values):
    """Return unique permission names in declaration order or raise ValueError."""
    if isinstance(values, str) or not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("permissions must be a collection of names")
    result = []
    for value in values:
        if (not isinstance(value, str) or len(value) > 64
                or not PERMISSION.fullmatch(value)):
            raise ValueError("invalid permission name")
        if value not in result:
            result.append(value)
    return tuple(result)


def instantiate_module(loaded):
    """Accept a Module instance, subclass or zero-argument factory returning one."""
    if isinstance(loaded, Module):
        return loaded
    if isinstance(loaded, type) and issubclass(loaded, Module):
        return loaded()
    if callable(loaded) and not isinstance(loaded, type):
        result = loaded()
        if isinstance(result, Module):
            return result
        raise TypeError("module factory must return a Module instance")
    raise TypeError("entry point must resolve to a Module class, instance or factory")


def discover_modules():
    """Return installed module entry points without importing module code."""
    return {item.name: item for item in entry_points(group=MODULE_GROUP)
            if isinstance(item.name, str) and NAME.fullmatch(item.name)}


def parse_module_configs(entries):
    """Parse repeatable ``NAME=JSON`` CLI values into a name -> object dict."""
    configs = {}
    for raw in entries:
        if not isinstance(raw, str) or "=" not in raw:
            raise ValueError("module config must be NAME=JSON")
        name, text = raw.split("=", 1)
        if not NAME.fullmatch(name) or name in configs:
            raise ValueError("invalid or duplicate module config name")
        if text.startswith("@"):
            if len(text) < 2 or "\0" in text:
                raise ValueError("invalid module config file")
            try:
                with open(text[1:], "rb") as handle:
                    raw_bytes = handle.read(64001)
            except OSError:
                raise ValueError("module config file unreadable") from None
            if len(raw_bytes) > 64000:
                raise ValueError("module config too large")
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("module config file must be UTF-8") from None
        if len(text) > 64000:
            raise ValueError("module config too large")
        value = json.loads(text, object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError("module config must be a JSON object")
        configs[name] = value
    return configs


class ModuleRegistry:
    """Per-module view of the real Registry.

    ``add`` records every accepted operation and turns a duplicate/reserved
    name into ``operation_conflict``.  All other registry attributes are
    delegated unchanged, so details such as ``registry.tools`` keep working
    for existing adapters and plugins.
    """

    def __init__(self, registry, module_name):
        self._registry = registry
        self._module_name = module_name
        self.added = []

    @property
    def tools(self):
        return self._registry.tools

    @property
    def replay_safe(self):
        return self._registry.replay_safe

    def add(self, name, handler, description, schema, *, enabled=False, read_only=False,
            writes_local=False, replay_safe=False):
        if isinstance(name, str) and (name in self._registry.tools
                                      or name in RESERVED_OPERATIONS):
            raise OperationConflict()
        try:
            self._registry.add(
                name, handler, description, schema, enabled=enabled,
                read_only=read_only, writes_local=writes_local, replay_safe=replay_safe)
        except ValueError:
            if isinstance(name, str) and name in self._registry.tools:
                raise OperationConflict() from None
            raise ModuleError("invalid_operation") from None
        self.added.append(name)

    def rollback(self):
        for name in reversed(self.added):
            self._registry.tools.pop(name, None)
            self._registry.replay_safe.discard(name)
        self.added.clear()

    def __getattr__(self, attribute):
        return getattr(self._registry, attribute)


def _module_metadata(module):
    if not isinstance(module, Module):
        raise ValueError("module must be a Module instance")
    name = getattr(module, "name", None)
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("invalid module name")
    version = getattr(module, "version", "0")
    if not isinstance(version, str) or len(version) > 32:
        raise ValueError("invalid module version")
    description = getattr(module, "description", "")
    if not isinstance(description, str):
        raise ValueError("invalid module description")
    requires = getattr(module, "requires", ())
    if isinstance(requires, str) or not isinstance(requires, (list, tuple)):
        raise ValueError("module requires must be a list of module names")
    normalized_requires = []
    for dependency in requires:
        if (not isinstance(dependency, str) or not NAME.fullmatch(dependency)
                or dependency == name or dependency in normalized_requires):
            raise ValueError("invalid module dependency")
        normalized_requires.append(dependency)
    try:
        permissions = normalize_permissions(getattr(module, "permissions", ()))
    except ValueError:
        raise ValueError("invalid module permissions") from None
    schema = getattr(module, "config_schema", None)
    if schema is None:
        schema = {"type": "object"}
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        raise ValueError("module config_schema must describe an object")
    try:
        encode(schema)
        validate_schema(schema)
    except (TypeError, ValueError):
        raise ValueError("invalid module config schema") from None
    return {
        "name": name,
        "version": version,
        "description": description[:500],
        "requires": tuple(normalized_requires),
        "permissions": permissions,
        "config_schema": dict(schema),
    }


class ModuleManager:
    """Owns module configuration, permission gates, loading and reporting."""

    def __init__(self, registry, *, permissions=()):
        self.registry = registry
        self.granted = set(normalize_permissions(permissions))
        self._specs = {}
        self._reports = {}
        self._loaded = []
        self._loaded_flag = False
        registry.module_manager = self

    def grant(self, permissions):
        """Grant additional permission names before modules are loaded."""
        if self._loaded_flag:
            raise RuntimeError("cannot change grants after modules are loaded")
        self.granted.update(normalize_permissions(permissions))

    def module(self, name):
        """The loaded, enabled module instance named ``name``, or ``None``."""
        spec = self._specs.get(name)
        row = self._reports.get(name)
        if not spec or spec.get("module") is None or not row or row.get("status") != "enabled":
            return None
        return spec["module"]

    def add(self, module, config=None, *, enabled=True, source="builtin"):
        """Register a module definition/config; loading happens in ``load``."""
        if self._loaded_flag:
            raise RuntimeError("cannot add modules after loading")
        module = instantiate_module(module)
        metadata = _module_metadata(module)
        name = metadata["name"]
        if name in self._specs:
            raise ValueError("duplicate module name")
        if len(self._specs) >= MAX_MODULES:
            raise ValueError("too many modules")
        if type(enabled) is not bool or not isinstance(source, str) or not source:
            raise ValueError("invalid module state")
        config = {} if config is None else config
        spec = {
            "module": module,
            "config": config,
            "enabled": enabled,
            "source": source[:64],
            "initial_error": None,
            **metadata,
            "operations": [],
        }
        self._specs[name] = spec
        self._reports[name] = self._report_row(name, "pending", None)
        return module

    def add_unavailable(self, name, error="module_load_failed", *, enabled=True,
                        source="installed"):
        """Record a module whose entry point could not be loaded/instantiated."""
        if self._loaded_flag:
            raise RuntimeError("cannot add modules after loading")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("invalid module name")
        if name in self._specs:
            raise ValueError("duplicate module name")
        if len(self._specs) >= MAX_MODULES:
            raise ValueError("too many modules")
        if not isinstance(error, str) or not ERROR_CODE.fullmatch(error):
            error = "module_load_failed"
        if type(enabled) is not bool or not isinstance(source, str) or not source:
            raise ValueError("invalid module state")
        self._specs[name] = {
            "module": None,
            "config": {},
            "enabled": enabled,
            "source": source[:64],
            "initial_error": error,
            "name": name,
            "version": "0",
            "description": "",
            "requires": (),
            "permissions": (),
            "config_schema": {"type": "object"},
            "operations": [],
        }
        self._reports[name] = self._report_row(name, "pending", None)

    def enable(self, name):
        self._change_enabled(name, True)

    def disable(self, name):
        self._change_enabled(name, False)

    def _change_enabled(self, name, enabled):
        if self._loaded_flag:
            raise RuntimeError("cannot change module state after loading")
        if name not in self._specs:
            raise ValueError("unknown module")
        self._specs[name]["enabled"] = enabled

    def _report_row(self, name, status, error, missing=()):
        spec = self._specs[name]
        return {
            "name": name,
            "version": spec["version"],
            "description": spec["description"],
            "source": spec["source"],
            "status": status,
            "error": error,
            "requires": list(spec["requires"]),
            "permissions": list(spec["permissions"]),
            "missing_permissions": list(missing),
            "operations": list(spec["operations"]) if status == "enabled" else [],
        }

    def _fail(self, name, error, missing=()):
        self._reports[name] = self._report_row(name, "failed", error, missing)
        return False

    @staticmethod
    def _validate_config(spec, config):
        if not isinstance(config, dict):
            raise ModuleError("invalid_config")
        try:
            encode(config)
        except (TypeError, ValueError):
            raise ModuleError("invalid_config") from None
        try:
            _check_schema(config, spec["config_schema"])
        except ToolError:
            raise ModuleError("invalid_config") from None

    @staticmethod
    def _safe_close(module):
        close = getattr(module, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _load_module(self, name):
        spec = self._specs[name]
        module = spec["module"]
        try:
            self._validate_config(spec, spec["config"])
        except ModuleError as exc:
            return self._fail(name, exc.code)
        try:
            module.configure(json.loads(encode(spec["config"])))
        except ModuleError as exc:
            self._safe_close(module)
            return self._fail(name, exc.code)
        except Exception:
            self._safe_close(module)
            return self._fail(name, "invalid_config")
        try:
            permissions = normalize_permissions(getattr(module, "permissions", ()))
        except ValueError:
            self._safe_close(module)
            return self._fail(name, "invalid_permissions")
        spec["permissions"] = permissions
        missing = [permission for permission in permissions
                   if permission not in self.granted]
        if missing:
            self._safe_close(module)
            return self._fail(name, "missing_permissions", missing)
        scoped = ModuleRegistry(self.registry, name)
        try:
            module.register(scoped)
        except ModuleError as exc:
            code = exc.code
        except Exception:
            code = "registration_failed"
        else:
            code = None
        if code is not None:
            scoped.rollback()
            self._safe_close(module)
            return self._fail(name, code)
        spec["operations"] = list(scoped.added)
        self._loaded.append(module)
        self._reports[name] = self._report_row(name, "enabled", None)
        return True

    def load(self):
        """Load enabled modules in dependency order, isolating every failure."""
        if self._loaded_flag:
            return self.report()
        self._loaded_flag = True
        states = {}
        for name, spec in self._specs.items():
            if not spec["enabled"]:
                states[name] = "disabled"
                self._reports[name] = self._report_row(name, "disabled", None)
        remaining = [name for name, spec in self._specs.items() if spec["enabled"]]
        while remaining:
            progressed = False
            for name in list(remaining):
                spec = self._specs[name]
                if spec["module"] is None:
                    self._fail(name, spec["initial_error"])
                    states[name] = "failed"
                    remaining.remove(name)
                    progressed = True
                    continue
                if any(dependency not in self._specs for dependency in spec["requires"]):
                    self._fail(name, "dependency_unavailable")
                    states[name] = "failed"
                    remaining.remove(name)
                    progressed = True
                    continue
                dependency_states = [states.get(dependency)
                                     for dependency in spec["requires"]]
                if any(state is None for state in dependency_states):
                    continue
                if any(state != "enabled" for state in dependency_states):
                    error = ("dependency_disabled" if "disabled" in dependency_states
                             else "dependency_failed")
                    self._fail(name, error)
                    states[name] = "failed"
                    remaining.remove(name)
                    progressed = True
                    continue
                loaded = self._load_module(name)
                states[name] = "enabled" if loaded else "failed"
                remaining.remove(name)
                progressed = True
            if not progressed:
                for name in remaining:
                    self._fail(name, "dependency_cycle")
                    states[name] = "failed"
                break
        return self.report()

    def report(self):
        """Return a copy of the module status/availability report."""
        result = []
        for name in sorted(self._reports):
            row = dict(self._reports[name])
            for key in ("requires", "permissions", "missing_permissions", "operations"):
                row[key] = list(row[key])
            result.append(row)
        return result

    def names(self):
        return sorted(self._specs)

    def __contains__(self, name):
        return name in self._specs

    def close(self):
        loaded, self._loaded = self._loaded, []
        for module in reversed(loaded):
            self._safe_close(module)
