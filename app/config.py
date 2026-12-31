"""Settings from the environment (and .env). Keys are never printed, logged or sent to the browser."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def public_url() -> str:
    """The address outside services call back on (the voice providers call the calendar tools here)."""
    return env("PUBLIC_BASE_URL", "https://setter-demo.greatodeal.tech").rstrip("/")
