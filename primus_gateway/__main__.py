"""Start a local stdin or Google Docs gateway."""
import argparse
import hashlib
import os
from pathlib import Path
import stat
import sys

from .core import Gateway, Registry, encode
from .git_plugin import GitPlugin
from .google_docs import document_id, serve


def _prepare_private_storage(database):
    database.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name != "nt":
        os.chmod(database.parent, 0o700)
        descriptor = os.open(database, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.close(descriptor)
        os.chmod(database, 0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--allow", action="append", default=[],
                        help="Allowed committed path pattern; repeatable")
    parser.add_argument("--database", type=Path,
                        default=Path.home() / ".universal-gateway" / "rpc.sqlite3")
    parser.add_argument("--document", type=document_id)
    parser.add_argument("--key", type=Path,
                        help="Local service-account JSON (Docs transport only)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if bool(args.repo) != bool(args.allow):
        parser.error("--repo and explicit --allow patterns must be supplied together")
    if bool(args.document) != bool(args.key):
        parser.error("--document and --key must be supplied together")
    if args.once and not args.document:
        parser.error("--once requires --document")

    repo_root = args.repo.resolve(strict=True) if args.repo else None
    database = args.database.expanduser().resolve()
    if repo_root and database.is_relative_to(repo_root):
        parser.error("keep the journal outside the exposed repository")

    key = None
    if args.key:
        try:
            key = args.key.expanduser().resolve(strict=True)
        except OSError:
            parser.error("Google service-account key file does not exist")
        if not key.is_file() or (repo_root and key.is_relative_to(repo_root)):
            parser.error("keep a valid service-account key outside the exposed repository")
        if os.name != "nt" and stat.S_IMODE(key.stat().st_mode) & 0o077:
            parser.error("service-account key permissions must be restricted (chmod 600)")

    registry = Registry()
    if repo_root:
        GitPlugin(repo_root, args.allow).register(registry)

    _prepare_private_storage(database)
    scope = encode([str(repo_root) if repo_root else None, sorted(args.allow)])
    fingerprint = hashlib.sha256(scope.encode()).hexdigest()
    channel = ("docs:" + args.document if args.document else "stdin") + ":" + fingerprint
    gateway = Gateway(registry, database, channel)
    try:
        if args.document:
            try:
                from google.auth.transport.requests import AuthorizedSession
                from google.oauth2.service_account import Credentials
            except ImportError:
                parser.error('install Google Docs dependencies with: pip install "primus-gateway[docs]"')
            credentials = Credentials.from_service_account_file(
                str(key), scopes=["https://www.googleapis.com/auth/documents"]
            )
            with AuthorizedSession(credentials) as session:
                serve(session, args.document, gateway, once=args.once)
        else:
            for line in sys.stdin:
                for answer in gateway.responses(line):
                    print(answer, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        gateway.close()


if __name__ == "__main__":
    main()
