"""Single pydantic-settings model (JOBPILOT_ prefix).

Rules: every field has a default so `Settings()` always constructs; derived values are
filled in an after-validator; nothing here encodes a person, a region or a model id.
Never instantiate at import time; the CLI builds one Settings per invocation.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal, Self

from platformdirs import user_data_dir
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from jobpilot.domain import DEFAULT_REVIEW_THRESHOLD, CampaignKind

APP_DIR_NAME = "JobPilot"  # %LOCALAPPDATA%\JobPilot | ~/.local/share/JobPilot

AuthMode = Literal["none", "password", "proxy"]
SecretBackend = Literal["auto", "keyring", "dpapi", "fernet", "env"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


def default_data_dir() -> Path:
    # roaming=False on purpose: DPAPI blobs must not roam to another machine.
    return Path(user_data_dir(APP_DIR_NAME, appauthor=False))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JOBPILOT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    # storage
    data_dir: Path = Field(default_factory=default_data_dir)
    database_path: Path | None = None  # derived: data_dir / "jobpilot.db"

    # display; None -> active campaign's region pack default_tz -> "UTC"
    tz: str | None = None

    # web (Phase 2+; declared now so deployment stays env-only)
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    base_url: str | None = None  # derived: http://{host}:{port}
    auth_mode: AuthMode = "none"

    # sync (Phase 1)
    poll_seconds: int = Field(default=90, ge=15)
    backfill_days: int = Field(default=180, ge=1, le=3650)
    # Gmail quota: 6,000 units/min/user; keep 20% headroom for list/history/retries.
    gmail_units_per_minute: int = Field(default=4800, ge=100, le=6000)
    # Gmail categories excluded from backfill/incremental sync (decision D25).
    gmail_skip_categories: str = "promotions,social"
    body_retention_days: int = Field(default=90, ge=1)
    # calendar (decision D47). Both directions, unlike mail: the interview that matters most
    # has not happened yet, so the window has to reach forward as well as back.
    calendar_past_days: int = Field(default=180, ge=1, le=3650)
    calendar_future_days: int = Field(default=120, ge=1, le=3650)
    calendar_requests_per_minute: int = Field(default=60, ge=10, le=600)
    llm_body_chars: int = Field(default=4000, ge=500, le=20000)
    review_threshold: float = Field(default=DEFAULT_REVIEW_THRESHOLD, ge=0.0, le=1.0)

    # google oauth (Phase 1)
    google_client_secret_path: Path | None = None  # derived: secrets_dir / "client_secret.json"
    oauth_loopback_host: str = "127.0.0.1"  # Google recommends the literal loopback IP
    oauth_timeout_seconds: int = Field(default=300, ge=30)

    # LLM (decision D8: model ids only from config, "provider:model-id")
    classifier_model: str | None = None
    chat_model: str | None = None
    # Which second opinion the classifier may ask when its own rules cannot settle a message
    # (decision D44). 'rules' keeps everything local and offline, which is the default.
    triage: str = "rules"
    llm_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    # Base URL of an OpenAI-compatible server (Ollama, LM Studio, vLLM) for triage=openai_compat.
    llm_base_url: str | None = None
    # USD per million tokens, from the provider's price page for the configured model. Prices
    # change and vary per account, so they are configuration, never a table in the code: with
    # neither set, llm_call_log still records the tokens and leaves cost_usd empty.
    llm_price_input_per_mtok: float | None = Field(default=None, ge=0.0)
    llm_price_output_per_mtok: float | None = Field(default=None, ge=0.0)

    # secrets
    secret_backend: SecretBackend = "auto"
    fernet_key: SecretStr | None = None  # JOBPILOT_FERNET_KEY, non-Windows / containers

    # bootstrap of the first campaign (decision D16: never seeded by migrations)
    campaign_name: str | None = None
    campaign_kind: CampaignKind | None = None
    campaign_region_pack: str | None = None
    campaign_starts: date | None = None
    campaign_ends: date | None = None

    log_level: LogLevel = "INFO"

    @model_validator(mode="after")
    def _derive(self) -> Self:
        if self.database_path is None:
            self.database_path = self.data_dir / "jobpilot.db"
        if self.base_url is None:
            self.base_url = f"http://{self.host}:{self.port}"
        if self.google_client_secret_path is None:
            self.google_client_secret_path = self.data_dir / "secrets" / "client_secret.json"
        return self

    @property
    def client_secret_path(self) -> Path:
        assert self.google_client_secret_path is not None  # filled by _derive
        return self.google_client_secret_path

    @property
    def skip_categories(self) -> tuple[str, ...]:
        return tuple(c.strip().lower() for c in self.gmail_skip_categories.split(",") if c.strip())

    @property
    def skip_category_labels(self) -> frozenset[str]:
        """Gmail label ids for the skipped categories, e.g. CATEGORY_PROMOTIONS."""
        return frozenset(f"CATEGORY_{c.upper()}" for c in self.skip_categories)

    @property
    def skip_category_query(self) -> str:
        return " ".join(f"-category:{c}" for c in self.skip_categories)

    @property
    def db_path(self) -> Path:
        assert self.database_path is not None  # filled by _derive
        return self.database_path

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"

    @property
    def rules_dir(self) -> Path:
        return self.data_dir / "rules"  # user_senders.yaml lives here, never in the repo

    @property
    def imports_dir(self) -> Path:
        return self.data_dir / "imports"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def eval_dir(self) -> Path:
        # Labelled mail and run reports: real messages, so never the repo. Created on demand by
        # the eval commands rather than by ensure_dirs -- an install that never evaluates
        # anything should not carry an empty directory around.
        return self.data_dir / "eval"

    def effective_tz(self, fallback: str | None = None) -> str:
        return self.tz or fallback or "UTC"

    def campaign_bootstrap_complete(self) -> bool:
        return bool(self.campaign_name and self.campaign_kind and self.campaign_region_pack)

    def ensure_dirs(self) -> None:
        for p in (
            self.data_dir,
            self.secrets_dir,
            self.rules_dir,
            self.imports_dir,
            self.backups_dir,
            self.logs_dir,
        ):
            p.mkdir(parents=True, exist_ok=True)


__all__ = ["APP_DIR_NAME", "AuthMode", "LogLevel", "SecretBackend", "Settings", "default_data_dir"]
