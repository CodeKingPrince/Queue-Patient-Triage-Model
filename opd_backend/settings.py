from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Literal

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, repr=False)
class Settings:
    db_path: Path
    integration_key: str
    staff_key: str
    token_secret: str
    mode: Literal["demo", "protected"] = "protected"
    livekit_enabled: bool = False
    whatsapp_enabled: bool = False

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
        mode = os.getenv("OPD_MODE", "demo")
        key = os.getenv("OPD_INTEGRATION_KEY") or ""
        staff_key = os.getenv("OPD_STAFF_KEY") or ""
        token_secret = os.getenv("OPD_TOKEN_SECRET") or ""
        if mode == "demo":
            directory = Path(os.getenv("OPD_DEMO_DATA_DIR") or ROOT / ".opd-demo")
            db_path = directory / "synthetic-queue.sqlite3"
            key = key or secrets.token_urlsafe(32)
            staff_key = staff_key or secrets.token_urlsafe(32)
            token_secret = token_secret or demo_secret(directory)
        else:
            db_path = Path(os.getenv("OPD_DB_PATH") or ROOT / "Phase1" / "kgmu_queue.db")
        settings = cls(db_path, key, staff_key, token_secret, mode,
                       os.getenv("LIVEKIT_ENABLED") == "true", os.getenv("WHATSAPP_ENABLED") == "true")
        settings.validate()
        return settings

    def validate(self):
        if self.mode not in {"demo", "protected"}:
            raise ValueError("OPD_MODE must be demo or protected.")
        keys = (self.integration_key, self.staff_key, self.token_secret)
        if any(len(key) < 32 for key in keys) or len(set(keys)) != 3:
            raise ValueError("Configure three distinct OPD secrets of at least 32 characters.")

    def integration_status(self):
        return {
            "browser_speech": "browser_dependent",
            "livekit": "adapter_pending" if self.livekit_enabled else "disabled",
            "whatsapp": (
                "adapter_pending_simulator_available" if self.whatsapp_enabled else "simulator"
            ) if self.mode == "demo" else ("adapter_pending" if self.whatsapp_enabled else "disabled"),
        }


def demo_secret(directory):
    # This key signs only synthetic records and survives recreation of the demo container.
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / "demo-settings.sqlite3", timeout=5)) as connection:
        with connection:
            connection.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            connection.execute(
                "INSERT OR IGNORE INTO settings VALUES ('token_secret', ?)", (secrets.token_urlsafe(32),)
            )
            return connection.execute("SELECT value FROM settings WHERE key = 'token_secret'").fetchone()[0]
