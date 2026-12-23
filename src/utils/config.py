import os
import re
from pathlib import Path
from typing import Any
import yaml
from dotenv import load_dotenv


class Config:
    """Configuration manager with YAML and environment variable support"""

    def __init__(self, config_dir: str = "config"):
        self.config_dir = Path(config_dir)
        self._settings: dict[str, Any] = {}
        load_dotenv()

    def load(self) -> None:
        """Load configuration files"""
        settings_path = self.config_dir / "settings.yaml"
        if settings_path.exists():
            self._settings = self._load_yaml(settings_path)

    def _load_yaml(self, path: Path) -> dict:
        """Load YAML file with environment variable substitution"""
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        # Parse first, then fill ${VAR_NAME} into the string values. Done
        # the other way round — on the raw text — a database password or a
        # webhook containing a quote, a backslash or " #" was read as YAML
        # syntax: the value came out changed, or the file failed to load.
        pattern = re.compile(r"\$\{([^}]+)\}")

        def fill(value: Any) -> Any:
            if isinstance(value, str):
                return pattern.sub(lambda m: os.getenv(m.group(1), ""), value)
            if isinstance(value, dict):
                return {k: fill(v) for k, v in value.items()}
            if isinstance(value, list):
                return [fill(v) for v in value]
            return value

        return fill(yaml.safe_load(content) or {})

    def get(self, key: str, default: Any = None) -> Any:
        """Get config value using dot notation (e.g., 'broker.kis.app_key')"""
        keys = key.split(".")
        value = self._settings

        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            else:
                return default
            if value is None or value == "":
                return default

        return value

    @property
    def settings(self) -> dict:
        return self._settings

    def get_broker_name(self) -> str:
        """Get selected broker implementation."""
        broker = os.getenv("BROKER", "kis").strip().lower()
        if broker not in {"kis", "yfinance"}:
            raise ValueError("BROKER must be one of: kis, yfinance")
        return broker

    def get_trading_mode(self) -> str:
        """Get trading mode: paper or live."""
        mode = os.getenv("TRADING_MODE", "paper").strip().lower()
        if mode not in {"paper", "live"}:
            raise ValueError("TRADING_MODE must be one of: paper, live")
        return mode

    def get_kis_config(self) -> dict:
        """Get KIS broker configuration"""
        return {
            "app_key": os.getenv("KIS_APP_KEY", ""),
            "app_secret": os.getenv("KIS_APP_SECRET", ""),
            "account_no": os.getenv("KIS_ACCOUNT_NO", ""),
            "paper_trading": self.get_trading_mode() == "paper",
            "hts_id": os.getenv("KIS_HTS_ID", ""),
        }

    def get_risk_config(self) -> dict:
        """Get risk management configuration"""
        return self._settings.get("risk", {})

    def get_discord_config(self) -> dict:
        """Get Discord notification configuration"""
        discord_config = self._settings.get("discord", {})
        return {
            "enabled": discord_config.get("enabled", False),
            "webhook_url": discord_config.get("webhook_url", ""),
        }
