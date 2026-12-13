"""Start a local stdin or Google Docs gateway."""
import argparse
import hashlib
from pathlib import Path
import sys

from .core import Gateway, Registry, encode
from .git_plugin import GitPlugin
from .google_docs import document_id, serve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--allow", action="append", default=[], help="Allowed committed path pattern; repeatable")
    parser.add_argument("--database", type=Path, default=Path.home()/".universal-gateway"/"rpc.sqlite3")
    parser.add_argument("--document", type=document_id)
    parser.add_argument("--key", type=Path, help="Local service-account JSON (Docs transport only)")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if bool(args.repo) != bool(args.allow):
        parser.error("--repo and explicit --allow patterns must be supplied together")
    if bool(args.document) != bool(args.key):
        parser.error("--document and --key must be supplied together")
    if args.once and not args.document:
        parser.error("--once requires --document")
    registry = Registry()
    if args.repo:
        GitPlugin(args.repo, args.allow).register(registry)
    if args.key and args.repo and args.key.resolve().is_relative_to(args.repo.resolve()):
        parser.error("keep credentials outside the exposed repository")
    if args.repo and args.database.resolve().is_relative_to(args.repo.resolve()):
        parser.error("keep the journal outside the exposed repository")
    args.database.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    scope = encode([str(args.repo.resolve()) if args.repo else None, sorted(args.allow)])
    fingerprint = hashlib.sha256(scope.encode()).hexdigest()
    channel = ("docs:" + args.document if args.document else "stdin") + ":" + fingerprint
    gateway = Gateway(registry, args.database, channel)
    try:
        if args.document:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2.service_account import Credentials
            creds = Credentials.from_service_account_file(str(args.key),
                scopes=["https://www.googleapis.com/auth/documents"])
            with AuthorizedSession(creds) as session:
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
