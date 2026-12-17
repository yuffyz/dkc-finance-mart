"""Configuration loading.

Credentials come from the environment (or the macOS Keychain, via the export
lines in ~/.zshrc). Account names and the realm id come from config/accounts.yml
so that renaming an account in QBO is a one-line config change rather than a
code change.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]   # app/src/dkc_finance_mart/connectors/config.py
APP_ROOT = REPO_ROOT / "app"                      # the CLI: snapshots in cashflow/, reports in out/
DEFAULT_CONFIG = REPO_ROOT / "config" / "accounts.yml"

QBO_AUTH_BASE = "https://appcenter.intuit.com/connect/oauth2"
QBO_TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
QBO_API_BASE = "https://quickbooks.api.intuit.com"
QBO_SANDBOX_API_BASE = "https://sandbox-quickbooks.api.intuit.com"

ASPIRE_BASE_URL = "https://cloud-api.youraspire.com"


class ConfigError(RuntimeError):
    """Raised when required configuration or credentials are absent."""


def require_env(name: str, hint: str = "") -> str:
    val = os.environ.get(name)
    if not val:
        suffix = f"  {hint}" if hint else ""
        raise ConfigError(f"{name} is not set.{suffix}")
    return val


@dataclass(frozen=True)
class Settings:
    realm_id: str
    minor_version: int
    accounts: dict
    exclusions: dict
    aspire_adjustment_sign: int
    sandbox: bool = False

    @property
    def api_base(self) -> str:
        return QBO_SANDBOX_API_BASE if self.sandbox else QBO_API_BASE

    def account_name(self, key: str) -> str:
        try:
            return self.accounts[key]
        except KeyError:
            raise ConfigError(
                f"No account mapped for '{key}' in config/accounts.yml"
            ) from None


@lru_cache(maxsize=None)
def load_settings(path: str | Path = DEFAULT_CONFIG) -> Settings:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config not found: {path}")
    raw = yaml.safe_load(path.read_text()) or {}
    qbo = raw.get("qbo", {})

    # A sandbox realm is a different company with unrelated data, so this is
    # opt-in per invocation and never inherited from the config file.
    sandbox = os.environ.get("QBO_SANDBOX", "").lower() in {"1", "true", "yes"}

    return Settings(
        realm_id=os.environ.get("QBO_REALM_ID") or qbo.get("realm_id", ""),
        minor_version=int(qbo.get("minor_version", 75)),
        accounts=raw.get("accounts", {}),
        exclusions=raw.get("exclusions", {}),
        aspire_adjustment_sign=int(raw.get("aspire_adjustment_sign", 1)),
        sandbox=sandbox,
    )
