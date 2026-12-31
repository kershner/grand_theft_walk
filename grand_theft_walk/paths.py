"""Paths shared by the application and its command-line tools."""

from pathlib import Path


PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
LOCAL_CONFIG = ROOT / "runtime" / "config"


def local_config_file(name):
    """Prefer the current location, with support for existing root files."""
    current = LOCAL_CONFIG / name
    legacy = ROOT / name
    return legacy if not current.exists() and legacy.is_file() else current
