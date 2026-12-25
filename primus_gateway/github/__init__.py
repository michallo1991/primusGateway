"""GitHub REST module (``github.*``) for Primus Gateway."""
from .client import GitHubClient, normalize_api_url
from .credentials import CredentialStore
from .module import (CREDENTIAL_PERMISSION, GITHUB_CONFIG_SCHEMA, GitHubModule,
                     GitHubService, MODULE_NAME, MODULE_VERSION, NETWORK_PERMISSION,
                     READ_PERMISSION, WRITE_PERMISSION, github_permissions)

__all__ = [
    "CREDENTIAL_PERMISSION",
    "CredentialStore",
    "GITHUB_CONFIG_SCHEMA",
    "GitHubClient",
    "GitHubModule",
    "GitHubService",
    "MODULE_NAME",
    "MODULE_VERSION",
    "NETWORK_PERMISSION",
    "READ_PERMISSION",
    "WRITE_PERMISSION",
    "github_permissions",
    "normalize_api_url",
]
