"""``.env`` loading, with no third-party dependency.

Providers read their credentials from constructor arguments or from
``os.environ``. So that a key in a ``.env`` file works with no code,
importing the package calls :func:`autoload`, which reads ``.env`` from
the working directory and sets only the variables this package itself
uses (:data:`PACKAGE_ENV_VARS`). Everything else in the file is left
alone, so a ``.env`` shared with another tool cannot leak its database
URLs or other keys into this process through this package.

Variables already set in the environment always win. Set
``PAPERTRADE_INDIA_NO_DOTENV=1`` to turn the automatic load off.

:func:`load_env` is the explicit form, for another path or for loading
every variable in a file:

>>> from papertrade_india import load_env
>>> load_env("config/prod.env")
['UPSTOX_ACCESS_TOKEN']
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

# Every environment variable the package reads. The automatic load sets
# these and nothing else.
PACKAGE_ENV_VARS: frozenset[str] = frozenset({
    "UPSTOX_ACCESS_TOKEN",
    "DHAN_CLIENT_ID",
    "DHAN_ACCESS_TOKEN",
    "KITE_API_KEY",
    "KITE_ACCESS_TOKEN",
    "ALPHA_VANTAGE_API_KEY",
    "TWELVE_DATA_API_KEY",
    "FINNHUB_API_KEY",
    "PAPERTRADE_INDIA_KILL_SWITCH",
})

_OPT_OUT_ENV = "PAPERTRADE_INDIA_NO_DOTENV"

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def load_env(
    path: str | os.PathLike[str] = ".env",
    *,
    override: bool = False,
    only: Iterable[str] | None = None,
) -> list[str]:
    """Load ``KEY=VALUE`` pairs from ``path`` into ``os.environ``.

    Returns the names that were set, in file order; values are never
    returned or logged. ``only`` limits the load to those names; other
    keys in the file are ignored.

    Rules:

    - A missing file is not an error: nothing is set and ``[]`` is returned.
    - A variable that is already set is left alone, so the real environment
      wins over the file. Pass ``override=True`` to let the file win.
    - Blank lines and lines starting with ``#`` are skipped. A leading
      ``export`` is allowed.
    - A value may be wrapped in single or double quotes. Outside quotes, a
      ``#`` preceded by whitespace starts a comment.
    - A key with an empty value is skipped, so the blank placeholders in a
      copied ``.env.example`` do not mask a variable set elsewhere.
    - A line that is not ``KEY=VALUE``, or whose key is not a valid
      variable name, is skipped with a warning that names the line number.
    """
    env_path = Path(path)
    if not env_path.is_file():
        return []

    allowed = None if only is None else frozenset(only)
    loaded: list[str] = []
    text = env_path.read_text(encoding="utf-8-sig")
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.match(key):
            # A filtered load may be reading a file shared with other
            # tools; its odd lines are not this package's to report.
            log = logger.warning if allowed is None else logger.debug
            log("%s:%d is not KEY=VALUE; skipped", env_path, number)
            continue
        if allowed is not None and key not in allowed:
            continue
        value = _clean_value(value)
        if not value:
            continue
        if key in os.environ and not override:
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded


def autoload() -> list[str]:
    """Load this package's own variables from ``./.env``. Runs on import.

    Sets only names in :data:`PACKAGE_ENV_VARS`, never overrides a
    variable that is already set, and never raises: an unreadable file is
    logged at debug level and ignored. Does nothing when
    ``PAPERTRADE_INDIA_NO_DOTENV`` is set to a true value.
    """
    if os.environ.get(_OPT_OUT_ENV, "").strip().lower() in ("1", "true", "yes", "on"):
        return []
    try:
        return load_env(".env", only=PACKAGE_ENV_VARS)
    except (OSError, UnicodeError) as e:
        logger.debug("Could not read .env: %s", type(e).__name__)
        return []


def _clean_value(value: str) -> str:
    """Strip whitespace, matching quotes, and an unquoted trailing comment."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    comment = re.search(r"\s#", value)
    if comment:
        value = value[: comment.start()].rstrip()
    return value
