"""GitHub API credentials stored only in an explicit OS credential backend.

The configuration stores only a random reference bound to the exact API URL.
There is no plaintext fallback, environment secret or token in CLI arguments.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import re
import secrets
import sys
import warnings

from ..mcp_secrets import os_backend, validate_token
from .client import normalize_api_url

SERVICE = "Primus Gateway GitHub"
REF = re.compile(r"[0-9a-f]{32}")


def account(api_url, reference):
    """Return the backend account key bound to one API URL and reference."""
    url = normalize_api_url(api_url)
    if not isinstance(reference, str) or not REF.fullmatch(reference):
        raise ValueError("invalid GitHub credential reference")
    identity = "\0".join((url, reference))
    return "github-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


class CredentialStore:
    """Store GitHub tokens in the OS credential backend, keyed by URL + reference."""

    def __init__(self, backend=None):
        self.backend = backend if backend is not None else os_backend()

    def create(self, api_url, token):
        validate_token(token)
        reference = secrets.token_hex(16)
        key = account(api_url, reference)
        try:
            if self.backend.get_password(SERVICE, key) is not None:
                raise RuntimeError("reference already exists")
            self.backend.set_password(SERVICE, key, token)
            if self.backend.get_password(SERVICE, key) != token:
                raise RuntimeError("credential could not be verified")
        except Exception:
            raise RuntimeError("could not save GitHub credential in OS store") from None
        return reference

    def get(self, api_url, reference):
        key = account(api_url, reference)
        try:
            token = self.backend.get_password(SERVICE, key)
            if token is None:
                raise ValueError("missing")
            return validate_token(token)
        except Exception:
            raise RuntimeError("GitHub credential missing or unavailable in OS store") from None

    def delete(self, api_url, reference):
        key = account(api_url, reference)
        try:
            self.backend.delete_password(SERVICE, key)
        except Exception:
            raise RuntimeError("could not delete GitHub credential from OS store") from None


def main():
    parser = argparse.ArgumentParser(description="Manage local GitHub API token references")
    parser.add_argument("action", choices=("store", "delete"))
    parser.add_argument("--api-url", default="https://api.github.com",
                        help="GitHub API base URL (default: https://api.github.com)")
    parser.add_argument("--reference", help="credential reference (required for delete)")
    args = parser.parse_args()
    try:
        url = normalize_api_url(args.api_url)
        store = CredentialStore()
        if args.action == "store":
            if args.reference or not sys.stdin.isatty():
                raise ValueError("store requires an interactive terminal and no existing reference")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("GitHub token (hidden): ")
            print("Credential reference: " + store.create(url, token))
        else:
            if not args.reference:
                raise ValueError("delete requires --reference")
            store.delete(url, args.reference)
            print("Credential deleted.")
    except (ValueError, RuntimeError, getpass.GetPassWarning, OSError):
        parser.exit(1, "GitHub credential operation failed; check configuration and OS credential store.\n")


if __name__ == "__main__":
    main()
