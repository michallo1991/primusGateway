"""Small stdlib-only GitHub REST client with strict transport boundaries.

- API URL must be HTTPS (plain HTTP only for literal loopback tests/endpoints).
- Normal API calls never follow redirects.
- Action job logs may follow at most three redirects; unsigned redirect
  targets are restricted to GitHub log hosts and the Authorization header is
  dropped whenever the host changes.
- Responses are bounded; errors map to stable, non-sensitive gateway codes.
"""
from __future__ import annotations

import http.client
import json
import select
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from ..core import ToolError, unique

ACCEPT = "application/vnd.github+json"
API_VERSION = "2022-11-28"
USER_AGENT = "primus-gateway"
MAX_RESPONSE_BYTES = 1_000_000
MAX_LOG_BYTES = 4_000_000
MAX_IDLE_CONNECTIONS = 4  # per scheme/host/port
IDEMPOTENT_METHODS = frozenset(("GET", "HEAD", "OPTIONS", "PUT", "DELETE"))
REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
REDIRECT_HOST_SUFFIXES = (".githubusercontent.com", ".blob.core.windows.net")


def normalize_api_url(value):
    """Validate and normalize a GitHub API base URL."""
    if (not isinstance(value, str) or not 1 <= len(value) <= 512
            or any(ord(char) <= 32 or ord(char) >= 127 for char in value)
            or "\\" in value):
        raise ValueError("invalid GitHub API URL")
    url = urlsplit(value)
    try:
        port = url.port
    except ValueError:
        raise ValueError("invalid GitHub API URL") from None
    if (url.scheme not in ("http", "https") or not url.hostname
            or url.username is not None or url.password is not None
            or url.query or url.fragment
            or (url.path and not url.path.startswith("/"))
            or "%" in url.netloc or not (port is None or 1 <= port <= 65535)):
        raise ValueError("invalid GitHub API URL")
    if url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1"):
        raise ValueError("plain HTTP GitHub API is restricted to literal loopback addresses")
    path = url.path.rstrip("/")
    return url.scheme + "://" + url.netloc + path


def _loopback(url):
    return url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")


def _redirect_target(current, location):
    if (not isinstance(location, str) or not location
            or any(ord(char) < 32 or ord(char) == 127 for char in location)):
        raise ToolError("github_redirect_blocked")
    target = urlsplit(urljoin(current, location))
    try:
        port = target.port
    except ValueError:
        raise ToolError("github_redirect_blocked") from None
    if (not target.hostname or target.username is not None or target.password is not None
            or target.fragment or "%" in target.netloc
            or not (port is None or 1 <= port <= 65535)):
        raise ToolError("github_redirect_blocked")
    initial = urlsplit(current)
    if target.scheme == "http":
        if not (_loopback(initial) and target.hostname in ("127.0.0.1", "::1")):
            raise ToolError("github_redirect_blocked")
    elif target.scheme != "https":
        raise ToolError("github_redirect_blocked")
    if target.hostname != initial.hostname:
        host = target.hostname.casefold()
        if not any(host.endswith(suffix) for suffix in REDIRECT_HOST_SUFFIXES):
            raise ToolError("github_redirect_blocked")
    return target.geturl()


def _next_page(headers):
    link = headers.get("link", "")
    for part in link.split(","):
        if 'rel="next"' not in part and "rel=next" not in part:
            continue
        start = part.find("<")
        end = part.find(">", start + 1)
        if start < 0 or end < 0:
            continue
        try:
            query = parse_qs(urlsplit(part[start + 1:end]).query)
            values = query.get("page")
            if values and values[0].isdigit():
                page = int(values[0])
                if 1 <= page <= 100000:
                    return page
        except (ValueError, TypeError):
            return None
    return None


class GitHubClient:
    """Bounded GitHub REST client. Callers pass only locally built paths."""

    def __init__(self, api_url="https://api.github.com", *, token=None,
                 token_provider=None, timeout=20,
                 max_response=MAX_RESPONSE_BYTES, max_log=MAX_LOG_BYTES):
        self.api_url = normalize_api_url(api_url)
        self._parsed = urlsplit(self.api_url)
        self._token = token
        self._token_provider = token_provider
        self.timeout = timeout if type(timeout) is int and 1 <= timeout <= 120 else 20
        self.max_response = max_response
        self.max_log = max_log
        self._ssl_context = ssl.create_default_context()
        self._pool = {}
        self._pool_lock = threading.Lock()
        self._closed = False

    def _bearer(self):
        if self._token_provider is not None:
            return self._token_provider()
        return self._token

    @staticmethod
    def _pool_key(url):
        return (url.scheme, url.hostname, url.port)

    def _new_connection(self, url):
        if url.scheme == "https":
            return http.client.HTTPSConnection(
                url.hostname, url.port, timeout=self.timeout,
                context=self._ssl_context)
        return http.client.HTTPConnection(url.hostname, url.port, timeout=self.timeout)

    @staticmethod
    def _usable(connection):
        sock = getattr(connection, "sock", None)
        if sock is None:
            return False
        try:
            readable, _, exceptional = select.select([sock], [], [sock], 0)
        except (OSError, ValueError):
            return False
        # An idle keep-alive socket has no pending bytes and is not at EOF.
        return not readable and not exceptional

    @staticmethod
    def _close_connection(connection):
        try:
            connection.close()
        except OSError:
            pass

    def _acquire(self, url):
        key = self._pool_key(url)
        while True:
            with self._pool_lock:
                idle = self._pool.get(key)
                connection = idle.pop() if idle else None
                if idle is not None and not idle:
                    del self._pool[key]
            if connection is None:
                return self._new_connection(url), False
            if self._usable(connection):
                return connection, True
            self._close_connection(connection)

    def _release(self, url, connection):
        key = self._pool_key(url)
        with self._pool_lock:
            if not self._closed:
                idle = self._pool.setdefault(key, [])
                if len(idle) < MAX_IDLE_CONNECTIONS:
                    idle.append(connection)
                    return
        self._close_connection(connection)

    def close(self):
        """Close idle pooled connections; safe to call more than once."""
        with self._pool_lock:
            self._closed = True
            idle = [connection for connections in self._pool.values()
                    for connection in connections]
            self._pool.clear()
        for connection in idle:
            self._close_connection(connection)

    @staticmethod
    def _error(status, headers):
        remaining = headers.get("x-ratelimit-remaining")
        if status == 429 or (status == 403 and remaining == "0"):
            raise ToolError("github_rate_limited")
        mapping = {
            401: "github_auth_failed",
            403: "github_forbidden",
            404: "github_not_found",
            409: "github_conflict",
            422: "github_validation_failed",
        }
        if status in mapping:
            raise ToolError(mapping[status])
        if 500 <= status <= 599:
            raise ToolError("github_unavailable")
        raise ToolError("github_request_failed")

    def _single_request(self, method, url, headers, body, limit):
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        attempts = 2 if method.upper() in IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            connection, reused = self._acquire(url)
            try:
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                status = response.status
                response_headers = {key.casefold(): value for key, value in response.getheaders()}
                data = response.read(limit + 1)
            except (socket.timeout, TimeoutError):
                self._close_connection(connection)
                raise ToolError("github_timeout") from None
            except (OSError, http.client.HTTPException, ssl.SSLError):
                self._close_connection(connection)
                # A kept-alive socket may have been closed while idle. Retry
                # once with a fresh connection only for safe/idempotent reads.
                if reused and attempt + 1 < attempts:
                    continue
                raise ToolError("github_unavailable") from None
            if len(data) <= limit and not response.will_close:
                self._release(url, connection)
            else:
                self._close_connection(connection)
            return status, response_headers, data
        raise ToolError("github_unavailable")

    def _request(self, method, path, *, query=None, body=None, max_bytes=None,
                 allow_redirects=False, truncate=False):
        """Perform one bounded request and return (status, headers, data, truncated)."""
        if not isinstance(path, str) or not path.startswith("/"):
            raise ToolError("github_request_failed")
        base_path = self._parsed.path.rstrip("/")
        full_path = base_path + path
        if query:
            items = [(key, value) for key, value in query.items() if value is not None]
            if items:
                full_path += "?" + urlencode(items)
        current = urlsplit(self.api_url + full_path[len(base_path):])
        headers = {
            "Accept": ACCEPT,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        payload = None
        if body is not None:
            try:
                payload = json.dumps(body, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")
            except (TypeError, ValueError):
                raise ToolError("invalid_arguments") from None
            if len(payload) > 64000:
                raise ToolError("github_request_too_large")
            headers["Content-Type"] = "application/json"
        bearer = self._bearer()
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        limit = self.max_response if max_bytes is None else max_bytes
        initial_host = current.hostname
        for hop in range(4):
            status, response_headers, data = self._single_request(
                method, current, headers, payload, limit)
            if status in REDIRECT_STATUSES:
                if not allow_redirects or hop >= 3:
                    raise ToolError("github_redirect_blocked")
                target = _redirect_target(current.geturl(),
                                          response_headers.get("location", ""))
                parsed = urlsplit(target)
                if parsed.hostname != initial_host and "Authorization" in headers:
                    headers = {key: value for key, value in headers.items()
                               if key != "Authorization"}
                method = "GET" if status == 303 else method
                payload = None
                headers.pop("Content-Type", None)
                current = parsed
                continue
            if status >= 400:
                self._error(status, response_headers)
            truncated = len(data) > limit
            if truncated:
                if truncate:
                    data = data[:limit]
                else:
                    raise ToolError("github_response_too_large")
            return status, response_headers, data, truncated
        raise ToolError("github_redirect_blocked")

    def request_json(self, method, path, *, query=None, body=None, auth_required=False):
        if auth_required and self._bearer() is None:
            raise ToolError("github_auth_required")
        status, headers, data, _ = self._request(method, path, query=query, body=body)
        if not data:
            return None, headers
        try:
            value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ToolError("github_protocol_error") from None
        return value, headers

    def request_text(self, path, *, query=None, auth_required=False):
        if auth_required and self._bearer() is None:
            raise ToolError("github_auth_required")
        _, _, data, truncated = self._request(
            "GET", path, query=query, max_bytes=self.max_log,
            allow_redirects=True, truncate=True)
        return data.decode("utf-8", "replace"), truncated


def repo_path(owner, repo, suffix=""):
    return "/repos/" + quote(owner, safe="") + "/" + quote(repo, safe="") + suffix
