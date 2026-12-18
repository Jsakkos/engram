"""Settings pinned by a ``.env`` file, written into the database at every start.

Keys are settings-export names in upper case (``TMDB_API_KEY``; ``ENGRAM_`` prefix
optional in the file, required in the process environment, which wins). File:
``ENGRAM_ENV_FILE`` (blank = off), else ``~/.engram/.env`` (packaged) or
``<repo>/.env``, then ``backend/.env``.
"""

import os
from difflib import get_close_matches
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from loguru import logger

from app.config import is_frozen

ENV_PREFIX = "ENGRAM_"
ENV_FILE_VAR = "ENGRAM_ENV_FILE"

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent

_pinned: dict[str, Any] = {}


def overridable_fields() -> list[str]:
    from app.services.config_transfer import exportable_fields

    return exportable_fields()


def find_env_file() -> Path | None:
    explicit = os.environ.get(ENV_FILE_VAR)
    if explicit is not None:
        if not explicit.strip():
            return None
        path = Path(explicit).expanduser()
        if not path.is_file():
            logger.warning(f"{ENV_FILE_VAR} names a file that does not exist: {path}")
            return None
        return path
    if is_frozen():
        candidates = [Path.home() / ".engram" / ".env"]
    else:
        candidates = [_REPO_ROOT / ".env", _BACKEND_DIR / ".env"]
    return next((p for p in candidates if p.is_file()), None)


def overrides_disabled() -> bool:
    value = os.environ.get(ENV_FILE_VAR)
    return value is not None and not value.strip()


def read_raw_overrides() -> dict[str, str]:
    if overrides_disabled():
        return {}
    allowed = set(overridable_fields())
    raw: dict[str, str] = {}

    path = find_env_file()
    if path is not None:
        unknown = []
        upper_names = [n.upper() for n in allowed]
        for key, value in dotenv_values(path).items():
            if value is None or key == ENV_FILE_VAR:
                continue
            prefixed = key.startswith(ENV_PREFIX)
            bare = key[len(ENV_PREFIX) :] if prefixed else key
            if bare.isupper() and bare.lower() in allowed:
                raw[bare.lower()] = value
            elif (
                prefixed
                or not key.isupper()
                or get_close_matches(bare, upper_names, n=1, cutoff=0.85)
            ):
                unknown.append(key)
        if unknown:
            logger.warning(
                f"Ignoring {len(unknown)} unknown setting(s) in {path} "
                f"(keys are setting names in upper case): {', '.join(sorted(unknown))}"
            )

    for key, value in os.environ.items():
        if key.upper().startswith(ENV_PREFIX):
            name = key[len(ENV_PREFIX) :].lower()
            if name in allowed:
                raw[name] = value
    return raw


async def load_env_overrides() -> dict[str, Any]:
    from app.services.config_transfer import _is_absent, _validate_field

    overrides: dict[str, Any] = {}
    for name, raw in read_raw_overrides().items():
        if _is_absent(name, raw):
            continue
        value, error = await _validate_field(name, raw, probe_paths=False)
        if error:
            logger.warning(f".env setting {name.upper()} ignored: {error}")
            continue
        overrides[name] = value
    return overrides


def env_overridden_fields() -> list[str]:
    return sorted(_pinned)


def env_override_conflicts(update: dict[str, Any]) -> list[str]:
    from app.services.config_transfer import _is_absent

    return sorted(
        k for k, v in update.items() if k in _pinned and not _is_absent(k, v) and v != _pinned[k]
    )


async def apply_env_overrides() -> list[str]:
    global _pinned
    try:
        overrides = await load_env_overrides()
        _pinned = dict(overrides)
        if not overrides:
            return []

        from app.services.config_service import get_config, update_config

        config = await get_config()
        changed = {k: v for k, v in overrides.items() if getattr(config, k, None) != v}
        if changed:
            await update_config(**changed)
            logger.info(f".env settings applied: {', '.join(sorted(changed))}")
        else:
            logger.info(f".env settings already in effect: {', '.join(sorted(overrides))}")
        return sorted(changed)
    except Exception:  # noqa: BLE001
        logger.warning("Could not apply .env settings; continuing without them", exc_info=True)
        return []
