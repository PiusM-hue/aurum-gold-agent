"""Configuration loader for Project AURUM (zero external dependencies)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(env_path: str | Path = ".env") -> None:
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    path = Path(env_path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


@dataclass(frozen=True)
class AurumConfig:
    # Branding / Custom Names
    project_name: str
    executor_name: str
    advisor_name: str
    lab_name: str

    # LLM Provider
    llm_provider: str
    llm_model: str
    gemini_api_key: str
    anthropic_api_key: str
    openai_api_key: str

    # Aurelius Server
    aurelius_host: str
    aurelius_port: int
    aurelius_shared_secret: str
    aurelius_cache_minutes: int

    # News Guard
    news_guard_enabled: bool
    news_blackout_before_min: int
    news_blackout_after_min: int
    news_calendar_url: str

    # Trading & Risk Shield Defaults
    symbol: str
    risk_per_trade_pct: float
    daily_max_drawdown_pct: float
    max_spread_pips: float
    cooldown_after_loss_min: int
    auto_breakeven_r: float
    breakeven_lock_pips: float

    # Storage & Notifications
    db_path: Path
    telegram_bot_token: str
    telegram_chat_id: str
    discord_webhook_url: str

    # Deriv Cloud Autonomous Execution (Demo & Live — $0 Forever)
    deriv_api_token: str = ""
    deriv_app_id: str = "1089"
    deriv_symbol: str = "frxXAUUSD"
    deriv_watchlist: tuple[str, ...] = (
        "frxXAUUSD",
        "frxXAGUSD",
        "cryBTCUSD",
        "cryETHUSD",
        "frxEURUSD",
        "frxGBPUSD",
        "frxUSDJPY",
        "1HZ75V",
        "1HZ100V",
    )
    deriv_max_open_positions: int = 2
    deriv_multiplier: int = 100
    deriv_allow_live: bool = False

    # Persistent Adaptive Trade Memory ("observe" | "active" | "off")
    memory_mode: str = "observe"
    memory_path: Path = Path("data/aurum_memory.json")

    @classmethod
    def load(cls, env_path: str | Path = ".env") -> "AurumConfig":
        load_dotenv(env_path)
        return cls(
            project_name=os.environ.get("AURUM_PROJECT_NAME", "AURUM"),
            executor_name=os.environ.get("AURUM_EXECUTOR_NAME", "MIDAS"),
            advisor_name=os.environ.get("AURUM_ADVISOR_NAME", "AURELIUS"),
            lab_name=os.environ.get("AURUM_LAB_NAME", "ALCHEMIST"),
            llm_provider=os.environ.get("LLM_PROVIDER", "gemini").strip().lower(),
            llm_model=os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite").strip(),
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            openai_api_key=os.environ.get("OPENAI_API_KEY", "").strip(),
            aurelius_host=os.environ.get("AURELIUS_HOST", "127.0.0.1").strip(),
            aurelius_port=_env_int("AURELIUS_PORT", 8787),
            aurelius_shared_secret=os.environ.get("AURELIUS_SHARED_SECRET", "").strip(),
            aurelius_cache_minutes=_env_int("AURELIUS_CACHE_MINUTES", 15),
            news_guard_enabled=_env_bool("NEWS_GUARD_ENABLED", True),
            news_blackout_before_min=_env_int("NEWS_BLACKOUT_BEFORE_MIN", 15),
            news_blackout_after_min=_env_int("NEWS_BLACKOUT_AFTER_MIN", 15),
            news_calendar_url=os.environ.get(
                "NEWS_CALENDAR_URL",
                "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            ).strip(),
            symbol=os.environ.get("SYMBOL", "XAUUSD").strip(),
            risk_per_trade_pct=_env_float("RISK_PER_TRADE_PCT", 1.0),
            daily_max_drawdown_pct=_env_float("DAILY_MAX_DRAWDOWN_PCT", 2.5),
            max_spread_pips=_env_float("MAX_SPREAD_PIPS", 3.5),
            cooldown_after_loss_min=_env_int("COOLDOWN_AFTER_LOSS_MIN", 20),
            auto_breakeven_r=_env_float("AUTO_BREAKEVEN_R", 0.8),
            breakeven_lock_pips=_env_float("BREAKEVEN_LOCK_PIPS", 1.0),
            db_path=Path(os.environ.get("AURUM_DB_PATH", "data/aurum_audit.sqlite3")),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
            deriv_api_token=os.environ.get("DERIV_API_TOKEN", "").strip(),
            deriv_app_id=os.environ.get("DERIV_APP_ID", "1089").strip(),
            deriv_symbol=os.environ.get("DERIV_SYMBOL", "frxXAUUSD").strip(),
            deriv_watchlist=tuple(
                s.strip()
                for s in os.environ.get(
                    "DERIV_WATCHLIST",
                    "frxXAUUSD,frxXAGUSD,cryBTCUSD,cryETHUSD,frxEURUSD,frxGBPUSD,frxUSDJPY,1HZ75V,1HZ100V",
                ).split(",")
                if s.strip()
            ),
            deriv_max_open_positions=_env_int("DERIV_MAX_OPEN_POSITIONS", 2),
            deriv_multiplier=_env_int("DERIV_MULTIPLIER", 100),
            deriv_allow_live=_env_bool("DERIV_ALLOW_LIVE", False),
            memory_mode=os.environ.get("MEMORY_MODE", "observe").strip().lower(),
            memory_path=Path(os.environ.get("MEMORY_PATH", "data/aurum_memory.json")),
        )
