from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    # Physical separation from code repo by default.
    return Path.home() / "NonZeroPath-Data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = Field(default="Ненулевой путь", alias="NZP_APP_NAME")
    host: str = Field(default="127.0.0.1", alias="NZP_HOST")
    port: int = Field(default=8000, alias="NZP_PORT")
    data_dir: Path = Field(default_factory=_default_data_dir, alias="NZP_DATA_DIR")
    content_dir: Path = Field(
        default_factory=lambda: Path(__file__).resolve().parents[1] / "content",
        alias="NZP_CONTENT_DIR",
    )
    log_level: str = Field(default="INFO", alias="NZP_LOG_LEVEL")
    require_auth: bool = Field(default=False, alias="NZP_REQUIRE_AUTH")
    trusted_hosts: str = Field(default="", alias="NZP_TRUSTED_HOSTS")  # comma-separated host[:port]
    cookie_secure: bool = Field(default=False, alias="NZP_COOKIE_SECURE")
    public_scheme: str = Field(default="", alias="NZP_PUBLIC_SCHEME")  # 'https' behind TLS proxy; '' derives from cookie_secure

    def validate_server_mode(self) -> None:
        if self.public_scheme not in {"", "http", "https"}:
            raise ValueError("NZP_PUBLIC_SCHEME must be '', 'http' or 'https'")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "db" / "app.db"

    @property
    def notes_dir(self) -> Path:
        return self.data_dir / "notes"

    @property
    def journal_dir(self) -> Path:
        return self.data_dir / "journal"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def pre_restore_dir(self) -> Path:
        # Safety backups must be outside the replaced data area.
        return self.data_dir.parent / f"{self.data_dir.name}-pre-restore"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_data_dirs(self) -> None:
        from app.storage.files import _checked_root
        paths = [
            self.data_dir,
            self.db_path.parent,
            self.notes_dir,
            self.journal_dir,
            self.artifacts_dir,
            self.backups_dir,
            self.pre_restore_dir,
            self.exports_dir,
            self.logs_dir,
        ]
        for p in [*paths, self.db_path]:
            _checked_root(p)
        for p in paths:
            p.mkdir(parents=True, exist_ok=True)

    def validate_local_only(self) -> None:
        self.validate_server_mode()
        # Local-only by default. Non-local bind is allowed only when auth is explicitly required
        # (server-mode preparation). Do NOT expose publicly before full per-user isolation is complete.
        if self.host not in {"127.0.0.1", "localhost", "::1"} and not self.require_auth:
            raise ValueError(
                f"Refusing to bind to non-local host {self.host!r} without NZP_REQUIRE_AUTH=1. "
                "Set NZP_HOST=127.0.0.1 for local-only mode, or enable auth-required server mode explicitly."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
