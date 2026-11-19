"""Paths whose contents must never be sent to a model.

The deny-list is enforced where content enters a prompt: the diff loader and
the repository tools. It is name-based, so it cannot catch a secret pasted into
an ordinary source file.
"""

from fnmatch import fnmatchcase
from pathlib import PurePosixPath

_NAME_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".htpasswd",
    ".git-credentials",
    ".dockercfg",
    "credentials*.json",
    "service-account*.json",
    "secrets.json",
    "secrets.yml",
    "secrets.yaml",
    "kubeconfig",
)
# Templates and public keys are meant to be committed and read.
_ALLOWED_NAMES = (".env.example", ".env.sample", ".env.template", ".env.dist")
_ALLOWED_SUFFIXES = (".pub",)
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})


def is_sensitive_path(path: str) -> bool:
    """True when ``path`` (repository-relative, POSIX style) may hold secrets."""
    parts = PurePosixPath(path.lower()).parts
    if not parts:
        return False
    name = parts[-1]
    if name in _ALLOWED_NAMES or name.endswith(_ALLOWED_SUFFIXES):
        return False
    if any(part in _SENSITIVE_DIRS for part in parts[:-1]):
        return True
    return any(fnmatchcase(name, pattern) for pattern in _NAME_PATTERNS)
