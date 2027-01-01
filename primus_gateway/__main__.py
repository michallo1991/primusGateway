"""Run the local Primus Gateway over stdin, Google Docs/Sheets, REST or MCP."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from . import VERSION_LABEL, __version__, paths, worktrees
from .builtin_modules import (BUILTIN_MODULE_NAMES, CONFIGURABLE_BUILTIN_MODULES,
                              AgentHarnessModule, GitModule, GitHubModule,
                              LegacyPluginModule, MCPModule, SillyTavernLiveModule,
                              SillyTavernModule, github_permissions,
                              harness_permissions, mcp_permissions)
from .core import MAX_RESPONSE, MIN_RESPONSE, RESPONSE_CEILING, Gateway, Registry, encode
from .diagnostics import diagnose, ready as installation_ready
from .mcp_config import combined_servers, parse_server
from .modules import (ModuleManager, discover_modules, instantiate_module,
                      normalize_permissions, parse_module_configs)
from .plugins import discover_plugins
from .google_docs import document_id, docs_url, serve
from .google_sheets import (
    MAX_ROWS, PAGING_THRESHOLD, WARN_ROWS, SheetsTransport, spreadsheet_id, create_mailbox,
)
from .google_auth import get_credentials
from .storage import ensure_private_file
from .process_lock import process_lock
from .policy import parse_policy, confirm_locally
from .transport import PollSchedule, serve_loop


def _prepare_private_storage(database):
    ensure_private_file(database)
    descriptor = os.open(database, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    os.close(descriptor)
    if os.name != "nt":
        os.chmod(database, 0o600)


def main(argv=None, *, report=None, reconnect=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version",
                        version="Primus Gateway " + VERSION_LABEL + " (" + __version__ + ")")
    parser.add_argument("--diagnose", action="store_true",
                        help="Print read-only local installation diagnostics as JSON and exit")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--allow", action="append", default=[],
                        help="Allowed committed path pattern; repeatable")
    parser.add_argument("--worktree", action="append", default=[], metavar="[ALIAS=]BRANCH_OR_FOLDER",
                        help="Serve an existing Git worktree instead of the configured checkout")
    parser.add_argument("--database", type=Path,
                        default=paths.database())
    parser.add_argument("--repo-map", type=Path, metavar="PATH",
                        help="Write repo-map.md to PATH (or to a directory) at startup; "
                             "default: next to --database")
    parser.add_argument("--no-repo-map", action="store_true",
                        help="Do not write the startup repo-map.md overview")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--document", type=document_id)
    transport.add_argument("--sheets", type=spreadsheet_id, help="Existing Sheets mailbox ID or URL")
    transport.add_argument("--create-sheets", metavar="TITLE", help="Create a fresh Sheets mailbox using OAuth")
    transport.add_argument("--rest", action="store_true",
                          help="Serve a local REST API over the same journaled RPC core")
    parser.add_argument("--tokens", type=Path,
                        help="Private JSON file of REST Bearer tokens (required with --rest)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="REST bind address; loopback by default")
    parser.add_argument("--port", type=int, default=8080,
                        help="REST port, 1-65535; defaults to 8080")
    parser.add_argument("--tls-cert", type=Path,
                        help="TLS certificate for the REST listener (requires --tls-key)")
    parser.add_argument("--tls-key", type=Path,
                        help="TLS private key for the REST listener (requires --tls-cert)")
    parser.add_argument("--key", type=Path,
                        help="Service-account JSON (Google transport authentication)")
    parser.add_argument("--oauth-client", type=Path,
                        help="Google OAuth desktop-client JSON")
    parser.add_argument("--token-file", type=Path,
                        help="Private OAuth token cache; defaults under the user profile")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--stop-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--reload-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--adaptive-poll", action="store_true",
                        help="Use bounded adaptive polling instead of a fixed 3 s interval")
    parser.add_argument("--archive-docs", action="store_true",
                        help="Archive exact old Docs pairs when the mailbox is large and idle")
    parser.add_argument("--archive-sheets", action="store_true",
                        help="Move old answered Sheets rows to the local journal when the mailbox is large and idle")
    parser.add_argument("--sheets-warn-rows", type=int, metavar="N",
                        help="Warn when a Sheets mailbox tab reaches N rows; default 3000, 0 disables")
    parser.add_argument("--sheets-max-response", type=int, metavar="BYTES",
                        help="Page Sheets responses above this size; default %d, %d-%d"
                        % (PAGING_THRESHOLD, MIN_RESPONSE, RESPONSE_CEILING))
    parser.add_argument("--max-response", type=int, metavar="BYTES", default=None,
                        help="Maximum response size in bytes for all transports; "
                             "default %d for Sheets and %d for other transports, %d-%d"
                             % (PAGING_THRESHOLD, MAX_RESPONSE, MIN_RESPONSE, RESPONSE_CEILING))
    parser.add_argument("--sheets-spill", type=int, metavar="BYTES", default=None,
                        help="Spill Sheets responses above BYTES to one private Drive JSON file "
                             "and put only a pointer in Responses; default 1500 with OAuth "
                             "(disabled for a service-account key), 0 disables")
    parser.add_argument("--no-sheets-spill", action="store_true",
                        help="Disable Drive spill files (keep full response rows in Sheets)")
    parser.add_argument("--sheets-spill-folder", metavar="DRIVE_FOLDER_ID",
                        help="Optional Drive folder ID for spilled responses (share it with a "
                             "service account when one is used)")
    parser.add_argument("--readback", action="store_true",
                        help="Mirror large Sheets responses to verified private Docs documents")
    parser.add_argument("--compact-sheets", action="store_true",
                        help="Use compact Unicode response cells (now the default; kept for compatibility)")
    parser.add_argument("--ascii-sheets", action="store_true",
                        help="Use the legacy ASCII-escaped 12,000-character response cells")
    parser.add_argument("--idle-fast-sheets", action="store_true", help="Skip historical reply bodies during idle polling (experimental)")
    parser.add_argument("--mcp-command", help="Configured local MCP server executable")
    parser.add_argument("--mcp-arg", action="append", default=[],
                        help="Argument for the configured MCP server; repeatable")
    parser.add_argument("--mcp-name", default="local", help="Short MCP server label")
    parser.add_argument("--mcp-server", action="append", default=[], help="Additional stdio server as JSON name/command/args; repeatable")
    parser.add_argument("--plugin", action="append", default=[],
                        help="Explicitly load an installed plugin entry point; repeatable")
    parser.add_argument("--st-library", type=Path,
                        help="Directory of SillyTavern cards/lorebooks/personas for the read-only headless st.* tools")
    parser.add_argument("--st-chats", action="store_true",
                        help="Let write-scoped tokens create and append SillyTavern-format chats under <st-library>/chats")
    parser.add_argument("--tool-policy", help="Exact-name JSON object: allow, ask or deny; unlisted tools denied")
    parser.add_argument("--local-approval", action="store_true", help="Open a local approval window for ask tools")
    parser.add_argument("--module", action="append", default=[],
                        help="Enable an installed primus_gateway.modules entry point; repeatable")
    parser.add_argument("--module-config", action="append", default=[], metavar="NAME=JSON",
                        help="JSON object configuration for --module NAME; repeatable")
    parser.add_argument("--grant-permission", action="append", default=[], metavar="PERM",
                        help="Grant a module permission name; repeatable")
    parser.add_argument("--disable-module", action="append", default=[], metavar="NAME",
                        help="Disable a built-in, plugin or module by name; repeatable")
    discovery = parser.add_mutually_exclusive_group()
    discovery.add_argument("--list-tools", action="store_true", help="Inspect locally configured tool names and permissions, without Google access")
    discovery.add_argument("--list-tools-json", action="store_true", help="Machine-readable local tool inventory; no Google access or journal")
    discovery.add_argument("--list-modules", action="store_true",
                           help="Inspect configured modules and their status, without Google access")
    discovery.add_argument("--list-modules-json", action="store_true",
                           help="Machine-readable module status report; no Google access or journal")
    parser.add_argument("--list-plugins", action="store_true",
                        help="List installed plugin entry points and exit")
    args = parser.parse_args(argv)
    if args.diagnose:
        report = diagnose()
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        raise SystemExit(0 if installation_ready(report) else 1)
    if args.list_plugins:
        for name in sorted(discover_plugins()):
            print(name)
        return
    if args.st_chats and not args.st_library:
        parser.error("--st-chats requires --st-library")
    if bool(args.repo) != bool(args.allow):
        parser.error("--repo and explicit --allow patterns must be supplied together")
    try:
        policy = parse_policy(args.tool_policy) if args.tool_policy is not None else None
    except (ValueError, RecursionError):
        parser.error('invalid --tool-policy JSON')
    if args.local_approval and policy is None:
        parser.error('--local-approval requires --tool-policy')
    try:
        module_configs = parse_module_configs(args.module_config)
    except (ValueError, RecursionError):
        parser.error("--module-config must be NAME=JSON with a JSON object")
    if len(args.module) != len(set(args.module)):
        parser.error("duplicate --module selection")
    if set(module_configs) - set(args.module) - CONFIGURABLE_BUILTIN_MODULES:
        parser.error("--module-config requires the matching --module (or a configurable built-in module name)")
    if len(args.plugin) != len(set(args.plugin)):
        parser.error("could not load the explicitly selected plugin")
    try:
        granted_permissions = set(normalize_permissions(args.grant_permission))
    except ValueError:
        parser.error("invalid --grant-permission")
    local_discovery = (args.list_tools or args.list_tools_json
                       or args.list_modules or args.list_modules_json)
    google_transport = bool(args.document or args.sheets or args.create_sheets)
    if local_discovery and google_transport:
        parser.error("local discovery does not accept a Google transport")
    if google_transport and (bool(args.key) == bool(args.oauth_client)):
        parser.error("Google transport requires exactly one of --key or --oauth-client")
    if not google_transport and (args.key or args.oauth_client or args.token_file):
        parser.error("Google authentication options require a Google transport")
    if (args.compact_sheets or args.ascii_sheets or args.idle_fast_sheets or args.readback
            or args.archive_sheets or args.no_sheets_spill or args.sheets_spill_folder
            or args.sheets_spill is not None) and not (args.sheets or args.create_sheets):
        parser.error("Sheets tuning options require a Sheets transport")
    if args.compact_sheets and args.ascii_sheets:
        parser.error("--compact-sheets and --ascii-sheets are mutually exclusive")
    if args.sheets_spill is not None and not 0 <= args.sheets_spill <= 1_000_000:
        parser.error("--sheets-spill must be between 0 and 1000000")
    if args.sheets_spill_folder is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", args.sheets_spill_folder):
        parser.error("invalid --sheets-spill-folder")
    if args.sheets_warn_rows is not None:
        if not (args.sheets or args.create_sheets):
            parser.error("Sheets tuning options require a Sheets transport")
        if not 0 <= args.sheets_warn_rows <= MAX_ROWS:
            parser.error("--sheets-warn-rows must be between 0 and %d" % MAX_ROWS)
    if args.sheets_max_response is not None:
        if not (args.sheets or args.create_sheets):
            parser.error("Sheets tuning options require a Sheets transport")
        if not MIN_RESPONSE <= args.sheets_max_response <= RESPONSE_CEILING:
            parser.error("--sheets-max-response must be between %d and %d"
                         % (MIN_RESPONSE, RESPONSE_CEILING))
    if args.max_response is not None and not (
            MIN_RESPONSE <= args.max_response <= RESPONSE_CEILING):
        parser.error("--max-response must be between %d and %d"
                     % (MIN_RESPONSE, RESPONSE_CEILING))
    if args.archive_docs and not args.document:
        parser.error("--archive-docs requires a Docs transport")
    if args.create_sheets and not args.oauth_client:
        parser.error("--create-sheets requires --oauth-client")
    if args.token_file and not args.oauth_client:
        parser.error("--token-file requires --oauth-client")
    rest_transport = bool(args.rest)
    if (args.tokens or args.host != "127.0.0.1" or args.port != 8080
            or args.tls_cert or args.tls_key) and not rest_transport:
        parser.error("REST listener options require --rest")
    if rest_transport:
        if not args.tokens:
            parser.error("--rest requires --tokens")
        if not 1 <= args.port <= 65535:
            parser.error("--port must be between 1 and 65535")
        if bool(args.tls_cert) != bool(args.tls_key):
            parser.error("--tls-cert and --tls-key must be supplied together")
        from .rest import is_loopback_host
        if not is_loopback_host(args.host) and not args.tls_cert:
            parser.error("--host must be a loopback address unless --tls-cert and --tls-key "
                         "are supplied; otherwise keep the listener on loopback behind "
                         "an HTTPS reverse proxy")
    if (args.stop_file or args.reload_file) and not google_transport:
        parser.error("--stop-file and --reload-file require a Google transport")
    if args.once and not google_transport:
        parser.error("--once requires a Google transport")
    try:
        extras = [parse_server(raw) for raw in args.mcp_server]
        servers = combined_servers(args.mcp_command, args.mcp_arg, args.mcp_name, extras)
    except (ValueError, RecursionError):
        parser.error("invalid MCP server configuration or duplicate server label")

    repo_root = args.repo.resolve(strict=True) if args.repo else None
    if repo_root and "git" in module_configs:
        parser.error("use either --repo/--allow or --module-config git, not both")
    if args.worktree:
        try:
            repo_root, module_configs = worktrees.apply(args.worktree, repo_root, module_configs)
        except ValueError as exc:
            parser.error(str(exc))
    database = args.database.expanduser().resolve()
    if repo_root and database.is_relative_to(repo_root) and not local_discovery:
        parser.error("keep the journal outside the exposed repository")

    key = None
    oauth_client = None
    token_file = None
    if args.key:
        try:
            key = args.key.expanduser().resolve(strict=True)
        except OSError:
            parser.error("Google service-account key file does not exist")
        if (not key.is_file() or key == database
                or (repo_root and key.is_relative_to(repo_root))):
            parser.error("keep a valid service-account key outside the exposed repository")
        if os.name != "nt" and stat.S_IMODE(key.stat().st_mode) & 0o077:
            parser.error("service-account key permissions must be restricted (chmod 600)")
    if args.oauth_client:
        try:
            oauth_client = args.oauth_client.expanduser().resolve(strict=True)
        except OSError:
            parser.error("Google OAuth desktop-client file does not exist")
        token_file = (args.token_file or paths.token_file(
            bool(args.sheets or args.create_sheets))).expanduser().resolve()
        if (not oauth_client.is_file()
                or (repo_root and (oauth_client.is_relative_to(repo_root) or token_file.is_relative_to(repo_root)))
                or oauth_client == database or token_file == database or token_file == oauth_client
                or (token_file.exists() and not token_file.is_file())):
            parser.error("keep OAuth client and token files outside the exposed repository")

    tokens_path = None
    if args.tokens:
        try:
            tokens_path = args.tokens.expanduser().resolve(strict=True)
        except OSError:
            parser.error("REST token file does not exist")
        if (not tokens_path.is_file() or tokens_path == database
                or (repo_root and tokens_path.is_relative_to(repo_root))):
            parser.error("keep the REST token file outside the exposed repository")
        if os.name != "nt" and stat.S_IMODE(tokens_path.stat().st_mode) & 0o077:
            parser.error("REST token file permissions must be restricted (chmod 600)")

    stop = args.stop_file.exists if args.stop_file else None
    approve = (lambda tool, arguments: confirm_locally(tool, arguments, stop=stop)) if args.local_approval else None
    registry = Registry(policy=policy, approve=approve)
    available_modules = discover_modules()
    disabled = set(args.disable_module)
    known_module_names = set(BUILTIN_MODULE_NAMES) | set(args.plugin) | set(available_modules)
    for name in disabled:
        if name not in known_module_names:
            parser.error("unknown module to disable: " + str(name)[:64])
    # Legacy activation flags keep their old opt-in meaning and implicitly
    # grant the permissions declared by the module they activate. New
    # --module entries require explicit --grant-permission for any declared
    # permission (a module without permissions needs no grant).
    if repo_root or "git" in module_configs:
        granted_permissions.update(GitModule.permissions)
    if args.st_library:
        granted_permissions.update(SillyTavernModule.permissions if args.st_chats
                                   else ("library.read",))
    if servers:
        granted_permissions.update(mcp_permissions(servers))
    if args.plugin:
        granted_permissions.add("plugin.execute")
    live_config = module_configs.get("sillytavern_live")
    if isinstance(live_config, dict):
        granted_permissions.add("sillytavern.control")
        if live_config.get("allow_generation") is True:
            granted_permissions.add("sillytavern.generate")
    agent_config = module_configs.get("agent_harness")
    if isinstance(agent_config, dict):
        granted_permissions.update(harness_permissions(agent_config))
    github_config = module_configs.get("github")
    if isinstance(github_config, dict):
        granted_permissions.update(github_permissions(github_config))
    manager = ModuleManager(registry, permissions=granted_permissions)
    if repo_root:
        git_config = {"repo": str(repo_root), "allow": list(args.allow)}
    else:
        git_config = module_configs.get("git", {})
    manager.add(
        GitModule(), git_config,
        enabled=(bool(repo_root) or "git" in module_configs) and "git" not in disabled,
        source="builtin")
    manager.add(
        SillyTavernModule(),
        {"library": str(args.st_library), "chats": bool(args.st_chats)} if args.st_library else {},
        enabled=bool(args.st_library) and "sillytavern" not in disabled, source="builtin")
    manager.add(
        MCPModule(), {"servers": servers} if servers else {},
        enabled=bool(servers) and "mcp" not in disabled, source="builtin")
    manager.add(
        SillyTavernLiveModule(), live_config if isinstance(live_config, dict) else {},
        enabled="sillytavern_live" in module_configs and "sillytavern_live" not in disabled,
        source="builtin")
    manager.add(
        AgentHarnessModule(), agent_config if isinstance(agent_config, dict) else {},
        enabled="agent_harness" in module_configs and "agent_harness" not in disabled,
        source="builtin")
    manager.add(
        GitHubModule(), github_config if isinstance(github_config, dict) else {},
        enabled="github" in module_configs and "github" not in disabled,
        source="builtin")
    if args.plugin:
        available_plugins = discover_plugins()
        for name in args.plugin:
            entry = available_plugins.get(name)
            if entry is None:
                parser.error("could not load the explicitly selected plugin")
            try:
                manager.add(LegacyPluginModule(name, entry), config={},
                            enabled=name not in disabled, source="plugin")
            except ValueError:
                parser.error("could not load the explicitly selected plugin")
    for name in args.module:
        entry = available_modules.get(name)
        if entry is None:
            parser.error("module is not installed: " + name)
        try:
            module = instantiate_module(entry.load())
            if module.name != name:
                raise ValueError("module name must match its entry point name")
            manager.add(module, module_configs.get(name, {}),
                        enabled=name not in disabled, source="installed")
        except Exception:
            if name not in manager:
                manager.add_unavailable(name, "module_load_failed",
                                        enabled=name not in disabled, source="installed")
            elif name not in disabled:
                parser.error("duplicate module name: " + name)
    manager.load()
    for row in manager.report():
        if row["status"] == "failed":
            print("module " + row["name"] + " unavailable: " + row["error"],
                  file=sys.stderr, flush=True)

    gateway = None
    mailbox_lock = ExitStack()
    try:
        if args.list_modules_json:
            print(encode(manager.report()), flush=True)
            return
        if args.list_modules:
            for row in manager.report():
                line = row["name"] + " = " + row["status"]
                if row["error"]:
                    line += " (" + row["error"] + ")"
                print(line)
            return
        if args.list_tools_json:
            from .tool_inventory import inventory
            print(encode(inventory(registry)), flush=True)
            return
        if args.list_tools:
            for name in sorted(registry.tools):
                print(name + ' = ' + registry.permission(name))
            return
        try:
            _prepare_private_storage(database)
        except OSError:
            parser.error("local journal directory must be private; choose a new private folder or restrict its permissions")
        if not args.no_repo_map and not local_discovery:
            try:
                from . import repo_map
                github_module = manager.module("github")
                github_service = getattr(github_module, "service", None)
                target = (args.repo_map.expanduser().resolve() if args.repo_map
                          else database.parent / "repo-map.md")
                if args.repo_map and target.is_dir():
                    target = target / "repo-map.md"
                repo_map.write_map(target, repo_root, module_configs,
                                   github=github_service)
            except Exception as exc:
                # The overview is a convenience; never block the gateway on it.
                print("repo-map: " + type(exc).__name__, file=sys.stderr, flush=True)
        scope_fields = [str(repo_root) if repo_root else None, sorted(args.allow), sorted(args.plugin), [str(args.st_library.resolve()), bool(args.st_chats)] if args.st_library else None,
                        [args.mcp_command, args.mcp_arg, args.mcp_name] if args.mcp_command else None]
        if extras:
            scope_fields.append({'mcp_servers': extras})
        if policy is not None:
            scope_fields.append({'tool_policy': policy})
        if (args.module or args.module_config or args.disable_module
                or args.grant_permission):
            # New module-control flags add a new scope component; existing
            # invocations keep the exact historical journal fingerprint.
            scope_fields.append({'module_control': {
                'module': sorted(args.module),
                'module_config': module_configs,
                'disable_module': sorted(args.disable_module),
                'grant_permission': sorted(args.grant_permission),
            }})
        scope = encode(scope_fields)
        fingerprint = hashlib.sha256(scope.encode()).hexdigest()
        if google_transport:
            try:
                from google.auth.transport.requests import AuthorizedSession
            except ImportError:
                parser.error('install Google dependencies with: pip install "primus-gateway[docs]"')
            scopes = None
            if args.sheets or args.create_sheets:
                scopes = ["https://www.googleapis.com/auth/drive.file" if oauth_client
                          else "https://www.googleapis.com/auth/spreadsheets"]
            stop = args.stop_file.exists if args.stop_file else None
            reload = args.reload_file.exists if args.reload_file else None
            if not args.create_sheets:
                # The worker owns both the token cache and the mailbox before
                # refreshing credentials or opening a consent window.
                mailbox_lock.enter_context(process_lock("sheets:" + args.sheets if args.sheets else "docs:" + args.document))
            if stop and stop():
                return
            auth = dict(service_account=key, oauth_client=oauth_client,
                        token_file=token_file, scopes=scopes)
            log = report if report is not None else lambda line: print(line, flush=True)
            if report is not None:
                credentials = None

                def connect():
                    nonlocal credentials
                    credentials = get_credentials(**auth, interactive=reconnect, reconnect=reconnect)
                    return 0

                # Reuse the polling backoff for failures before the first poll.
                # Only a successful mailbox read counts as online.
                serve_loop(connect, once=reconnect,
                           stop=lambda: credentials is not None or bool(stop and stop()),
                           log=lambda line: log(line) if not line.startswith("ONLINE") else None)
                if credentials is None:
                    return
            else:
                try:
                    credentials = get_credentials(**auth)
                except Exception as exc:
                    parser.error("Google authorization failed (" + type(exc).__name__ + "); check the OAuth client, consent and token cache")
            with AuthorizedSession(credentials) as session:
                if args.create_sheets:
                    args.sheets = create_mailbox(session, args.create_sheets)
                    print("Mailbox: https://docs.google.com/spreadsheets/d/" + args.sheets + "/edit", flush=True)
                    mailbox_lock.enter_context(process_lock("sheets:" + args.sheets))
                channel = ("sheets:" + args.sheets if args.sheets else "docs:" + args.document) + ":" + fingerprint
                if stop and stop():
                    return
                # Sheets get a large paging threshold by default; other
                # transports stay at MAX_RESPONSE unless the operator tuned
                # --max-response or --sheets-max-response explicitly.
                if args.sheets_max_response is not None:
                    max_response = args.sheets_max_response
                elif args.max_response is not None:
                    max_response = args.max_response
                elif args.sheets:
                    max_response = PAGING_THRESHOLD
                else:
                    max_response = MAX_RESPONSE
                gateway = Gateway(registry, database, channel, max_response=max_response)
                log("Worker started; mailbox lock acquired.")
                schedule = PollSchedule(adaptive=args.adaptive_poll)
                if args.sheets:
                    from .spill import DEFAULT_THRESHOLD as SPILL_DEFAULT
                    spill = (0 if args.no_sheets_spill else
                             (args.sheets_spill if args.sheets_spill is not None
                              else (0 if args.key else SPILL_DEFAULT)))
                    transport = SheetsTransport(
                        session, args.sheets,
                        compact=(args.compact_sheets or not args.ascii_sheets),
                        idle_fast=args.idle_fast_sheets,
                        warn_rows=(WARN_ROWS if args.sheets_warn_rows is None
                                   else args.sheets_warn_rows),
                        spill=spill,
                        spill_folder=args.sheets_spill_folder,
                        report=log)
                    worker = None
                    if args.readback:
                        from .readback import Worker
                        worker = Worker(gateway.db, gateway.channel, session, report=log,
                                        sheet_id=args.sheets)
                    archive = None
                    if args.archive_sheets:
                        from .archive import sheets_archiver
                        archive = sheets_archiver(transport, gateway.db, gateway.channel, report=log)
                        # A mailbox that is already full stops the first poll,
                        # before any idle cycle could rotate it.
                        try:
                            archive()
                        except Exception as exc:
                            log("MAINTENANCE | " + type(exc).__name__)
                    jobs = [job for job in (worker.flush if worker else None, archive) if job]
                    result = transport.serve(
                        gateway, once=args.once, stop=stop, reload=reload, log=log,
                        schedule=schedule,
                        on_idle=(lambda: [job() for job in jobs]) if jobs else None)
                else:
                    archive = None
                    if args.archive_docs:
                        from .archive import compact
                        url = docs_url(args.document)
                        archive = lambda: compact(session, url, gateway.db, gateway.channel)
                    result = serve(session, args.document, gateway, once=args.once, stop=stop,
                                   reload=reload, log=log, schedule=schedule, on_idle=archive)
                if result == "reload":
                    raise SystemExit(75)
        elif rest_transport:
            from .rest import load_tokens, serve
            try:
                tokens = load_tokens(tokens_path)
            except (ValueError, OSError, RecursionError):
                parser.error("REST token file must list 1..64 {token, scopes, campaign_id} entries")
            ssl_context = None
            if args.tls_cert:
                import ssl
                try:
                    ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
                    ssl_context.load_cert_chain(
                        certfile=str(args.tls_cert.expanduser().resolve(strict=True)),
                        keyfile=str(args.tls_key.expanduser().resolve(strict=True)))
                except (OSError, ValueError):
                    parser.error("could not load the TLS certificate and key pair")
            gateway = Gateway(registry, database, "rest:" + fingerprint)
            print("REST listener on http%s://%s:%d" % ("s" if ssl_context else "",
                                                       args.host, args.port), flush=True)
            serve(gateway, tokens, host=args.host, port=args.port,
                  log=lambda line: print(line, flush=True), ssl_context=ssl_context)
        else:
            gateway = Gateway(registry, database, "stdin:" + fingerprint)
            for line in sys.stdin:
                for answer in gateway.responses(line):
                    print(answer, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if gateway:
                gateway.close()
            manager.close()
        finally:
            mailbox_lock.close()


if __name__ == "__main__":
    main()
