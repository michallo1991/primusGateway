"""Create and validate private REST token files for Primus Gateway."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .rest import SCOPES, generate_token, load_tokens
from .storage import ensure_private_file


def create(*, path, scopes=("read",), campaign_id=None, force=False):
    """Write one freshly generated Bearer token entry with private permissions."""
    scopes = tuple(dict.fromkeys(scopes))
    if not scopes or not set(scopes) <= SCOPES:
        raise ValueError("scopes must be a non-empty subset of: read, write")
    target = Path(path).expanduser().resolve()
    if target.exists() and not target.is_file():
        raise ValueError("private storage target must be a regular file")
    if target.exists() and not force:
        raise FileExistsError("token file already exists (use --force to replace it)")
    token, metadata = generate_token(scopes=scopes, campaign_id=campaign_id)
    entry = {"token": token, **metadata}
    temporary = target.with_name(target.name + ".tmp")
    ensure_private_file(temporary)
    try:
        temporary.write_text(json.dumps([entry], ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
    finally:
        temporary.unlink(missing_ok=True)
    return entry


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create_parser = sub.add_parser("create", help="create a private token file")
    create_parser.add_argument("--output", type=Path, required=True)
    create_parser.add_argument("--scopes", default="read",
                               help="comma-separated scopes: read, write (default: read)")
    create_parser.add_argument("--campaign-id")
    create_parser.add_argument("--force", action="store_true",
                               help="replace an existing token file")
    check_parser = sub.add_parser("check", help="validate an existing token file")
    check_parser.add_argument("--tokens", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            scopes = [item.strip() for item in args.scopes.split(",") if item.strip()]
            entry = create(path=args.output, scopes=scopes,
                           campaign_id=args.campaign_id, force=args.force)
            print("Token file: " + str(Path(args.output).expanduser().resolve()))
            print("Token: " + entry["token"])
            print("Scopes: " + ", ".join(entry["scopes"]))
            return 0
        tokens = load_tokens(args.tokens.expanduser().resolve())
        print("Valid token file: %d token(s)" % len(tokens))
        return 0
    except (OSError, ValueError) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
