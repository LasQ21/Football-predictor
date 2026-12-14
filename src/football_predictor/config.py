"""Configuration: everything non-secret comes from config/settings.yaml; secrets from .env."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]

Mode = Literal["backtest", "paper"]


class PathsConfig(BaseModel):
    data: Path = Path("data")
    reports: Path = Path("reports")
    logs: Path = Path("logs")

    def resolved(self) -> PathsConfig:
        return PathsConfig(**{k: ROOT / v for k, v in self.model_dump().items()})


class DataConfig(BaseModel):
    base_url: str = "https://football-data.co.uk/mmz4281"
    leagues: list[str] = Field(default_factory=lambda: ["E0"])
    first_season: str = "1213"
    last_season: str = "2627"


class ModelConfig(BaseModel):
    elo_k: float = Field(20, gt=0)
    elo_home_adv: float = Field(60, ge=0)
    dc_half_life_days: float = Field(365, gt=0)
    dc_refit_days: int = Field(7, ge=1)
    dc_max_goals: int = Field(10, ge=5)
    dc_min_train_matches: int = Field(380, ge=50)
    use: Literal["elo", "dixon_coles", "blend"] = "dixon_coles"


class BettingConfig(BaseModel):
    bet_odds: Literal["avg", "max", "b365"] = "avg"
    initial_bankroll: float = Field(1000, gt=0)
    min_edge: float = Field(0.05, ge=0)
    max_edge: float = Field(0.25, gt=0)  # larger "edges" are model errors: no bet on the match
    max_odds: float = Field(5.0, gt=1)
    kelly_fraction: float = Field(0.25, gt=0, le=1)
    max_stake_pct: float = Field(0.03, gt=0, le=1)
    max_bets_per_round: int = Field(5, ge=1)
    min_stake: float = Field(10, ge=0)
    drawdown_kill: float = Field(0.30, gt=0, le=1)


class GateConfig(BaseModel):
    min_bets: int = 300
    min_roi: float = 0.0
    min_mean_clv: float = 0.0
    max_drawdown: float = 0.40


class Settings(BaseModel):
    mode: Mode = "backtest"
    paths: PathsConfig = Field(default_factory=PathsConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)
    betting: BettingConfig = Field(default_factory=BettingConfig)
    gate: GateConfig = Field(default_factory=GateConfig)


def load_settings(path: Path | None = None) -> Settings:
    path = path or ROOT / "config" / "settings.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    settings = Settings(**raw)
    settings.paths = settings.paths.resolved()
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


class Secrets(BaseSettings):
    """Loaded from the environment or ROOT/.env. Field names match the variables in
    .env.example. Never logged or printed: SecretStr hides the values in reprs."""

    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
    )

    football_data_api_key: SecretStr | None = None
    tg_bot: SecretStr | None = None  # bot token from @BotFather
    tg_chat_id: int | None = None  # the owner's chat id: the only user the bot serves
    webapp_signing_key: SecretStr | None = None  # Ed25519 private key (base64), relay pushes
    webapp_url: str | None = None  # https://<project>.vercel.app, the Mini App

    @field_validator("webapp_url")
    @classmethod
    def _https(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().rstrip("/")
        if not v.startswith("https://"):
            raise ValueError("WEBAPP_URL must start with https:// (Telegram requires it)")
        return v


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    return Secrets()
