import pytest

from pr_reviewer.change.sensitive import is_sensitive_path


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.local",
        "app/.env.production",
        "certs/server.pem",
        "deploy/server.KEY",
        "id_rsa",
        "home/.ssh/config",
        ".aws/credentials",
        "infra/terraform.tfstate",
        "infra/prod.tfvars",
        "config/credentials.json",
        "service-account-prod.json",
        ".npmrc",
        ".netrc",
    ],
)
def test_sensitive_paths(path):
    assert is_sensitive_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "app.py",
        "src/environment.py",
        "docs/env.md",
        ".env.example",
        "config/.env.sample",
        "keys/id_rsa.pub",
        "src/keyboard.py",
        "README.md",
        "",
    ],
)
def test_ordinary_paths(path):
    assert not is_sensitive_path(path)
