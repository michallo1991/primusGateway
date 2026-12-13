"""MCP Bearer credentials stored only in an explicit OS credential backend.

References are random and bound to the exact server label and endpoint.
No plaintext fallback, environment secret, or secret in a CLI argument.
"""
import argparse
import getpass
import hashlib
import re
import secrets
import sys
import warnings

SERVICE = "Primus Gateway MCP"
REF = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")


def validate_token(token):
    if not isinstance(token, str) or not 1 <= len(token) <= 8192 or not TOKEN.fullmatch(token):
        raise ValueError("invalid Bearer token format")
    return token


def account(name, url, reference):
    from .mcp_http import endpoint
    from .mcp_config import NAME
    if (not isinstance(name, str) or not NAME.fullmatch(name)
            or not isinstance(reference, str) or not REF.fullmatch(reference)):
        raise ValueError("invalid MCP credential reference")
    if endpoint(url).scheme != "https":
        raise ValueError("Bearer credentials require HTTPS")
    identity = "\0".join((name, url, reference))
    return "bearer-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def os_backend():
    # Select a known OS-backed implementation, never a configured third-party
    # fallback (such as a plaintext file). Optional dependency loaded lazily.
    try:
        if sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring
            return WinVaultKeyring()
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
            return Keyring()
        if sys.platform.startswith("linux"):
            from keyring.backends.SecretService import Keyring
            return Keyring()
    except Exception:
        pass
    raise RuntimeError("OS credential store unavailable; install primus-gateway[auth] and unlock the system keyring")


class CredentialStore:
    def __init__(self, backend=None):
        self.backend = backend if backend is not None else os_backend()

    def create(self, name, url, token):
        validate_token(token)
        reference = secrets.token_hex(16)
        key = account(name, url, reference)
        try:
            if self.backend.get_password(SERVICE, key) is not None:
                raise RuntimeError("reference already exists")
            self.backend.set_password(SERVICE, key, token)
            if self.backend.get_password(SERVICE, key) != token:
                raise RuntimeError("credential could not be verified")
        except Exception:
            raise RuntimeError("could not save MCP credential in OS store") from None
        return reference

    def get(self, name, url, reference):
        key = account(name, url, reference)
        try:
            token = self.backend.get_password(SERVICE, key)
            if token is None:
                raise ValueError("missing")
            return validate_token(token)
        except Exception:
            raise RuntimeError("MCP credential missing or unavailable in OS store") from None

    def delete(self, name, url, reference):
        key = account(name, url, reference)
        try:
            self.backend.delete_password(SERVICE, key)
        except Exception:
            raise RuntimeError("could not delete MCP credential from OS store") from None


def main():
    parser = argparse.ArgumentParser(description="Manage local MCP credential references")
    parser.add_argument("action", choices=("store", "delete"))
    parser.add_argument("--name", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--reference")
    args = parser.parse_args()
    try:
        store = CredentialStore()
        if args.action == "store":
            if args.reference or not sys.stdin.isatty():
                raise ValueError("store requires an interactive terminal and no existing reference")
            account(args.name, args.url, "0" * 32)
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("MCP Bearer token (hidden): ")
            print("Credential reference: " + store.create(args.name, args.url, token))
        else:
            store.delete(args.name, args.url, args.reference)
            print("Credential deleted.")
    except (ValueError, RuntimeError, getpass.GetPassWarning, OSError):
        parser.exit(1, "MCP credential operation failed; check configuration and OS credential store.\n")


if __name__ == "__main__":
    main()
