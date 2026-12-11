"""Project-root environment configuration loading."""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ENV_FILE = PROJECT_ROOT / ".env"
OWNER_PIN_ENV = "ORDERPILOT_DEMO_OWNER_PIN"
_REJECTED_DEMO_OWNER_PINS = frozenset(
    {
        "000000",
        "111111",
        "1234",
        "123456",
        "12345678",
        "73925184",
        "272727",
        "change-me",
        "changeme",
        "demo",
        "demo-pin",
        "password",
        "replace-me",
        "replace_me",
        "set-your-pin",
        "your-pin",
        "your-pin-here",
        "your_private_pin",
        "your_pin_here",
    }
)


def is_private_owner_pin_configured(value: str) -> bool:
    """Reject missing, public sample, and common placeholder demo PIN values."""
    normalized = value.strip().casefold()
    return bool(normalized and normalized not in _REJECTED_DEMO_OWNER_PINS)


def load_project_environment(
    *,
    dotenv_path: str | Path | None = None,
    override: bool = False,
) -> bool:
    """Load .env without replacing variables already present in the process."""
    path = Path(dotenv_path).expanduser() if dotenv_path is not None else PROJECT_ENV_FILE
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    if not path.is_file():
        return False
    return load_dotenv(dotenv_path=path, override=override)


def get_environment_value(name: str, default: str = "") -> str:
    """Load project configuration and return a stripped environment value."""
    load_project_environment()
    return os.getenv(name, default).strip()


def owner_pin_is_configured() -> bool:
    """Return whether a non-placeholder local demo-owner PIN is configured."""
    return is_private_owner_pin_configured(get_environment_value(OWNER_PIN_ENV))


def owner_pin_setup_message() -> str:
    """Return safe setup guidance for a missing local demo-owner PIN."""
    return (
        f"{OWNER_PIN_ENV} is missing or still has a sample value. Copy "
        ".env.example to .env in the project root, set a unique private local value for "
        f"{OWNER_PIN_ENV}, and restart Streamlit."
    )


load_project_environment()
