"""Optional personal settings, read from ~/.config/nori/config.toml.

Every key is optional. Without the file Nori assumes no home location, uses the system time zone and treats
~/Projects as the projects folder.

    home_place = "Perth, Western Australia"   # assumed for weather, time and local questions
    timezone = "Australia/Perth"              # how reset times and check times are shown
    projects_dir = "~/Code"                    # where relative workspace names are looked up
    voice = "~/voices/en_GB-alba-medium.onnx"  # any Piper voice; its .onnx.json must sit beside it

NORI_CONFIG overrides the file's location. The file is read on every use, so edits apply without a restart,
except the voice, which is loaded once when Nori starts.
"""

from __future__ import annotations

import os
import tomllib
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def path() -> Path:
    if os.environ.get('NORI_CONFIG'):
        return Path(os.environ['NORI_CONFIG'])
    base = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return base / 'nori' / 'config.toml'


def load() -> dict:
    try:
        with path().open('rb') as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def home_place() -> str:
    """The user's home location as they wrote it, or '' when none is set."""
    value = load().get('home_place')
    return value.strip() if isinstance(value, str) else ''


def location_hint() -> str:
    """A sentence for model instructions, or '' when no home location is set."""
    place = home_place()
    if not place:
        return ''
    return (f'The user lives in {place}. Assume that place for weather, time and local questions '
            'unless another place is named. ')


def timezone() -> tzinfo:
    value = load().get('timezone')
    if isinstance(value, str) and value.strip():
        try:
            return ZoneInfo(value.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return datetime.now().astimezone().tzinfo


def voice() -> Path | None:
    """A Piper voice chosen by the user, or None to use the voice installed by bin/setup-voice."""
    value = load().get('voice')
    if isinstance(value, str) and value.strip():
        return Path(os.path.expanduser(value.strip()))
    return None


def projects_dir() -> Path:
    value = load().get('projects_dir')
    if isinstance(value, str) and value.strip():
        return Path(os.path.expanduser(value.strip()))
    return Path.home() / 'Projects'
