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
        # Stage 1 safety guard: no network exposure by default.
        if self.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(
                f"Refusing to bind to non-local host {self.host!r}. "
                "Set NZP_HOST=127.0.0.1 for local-only mode."
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
