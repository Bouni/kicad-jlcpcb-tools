"""Read the plugin's own version, which each PCM build writes to VERSION."""

import os

_VERSION_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "VERSION"
)


def plugin_version() -> str:
    """Return the version the plugin's files on disk carry, or "unknown"."""
    try:
        with open(_VERSION_FILE, encoding="utf-8") as version:
            return version.read().strip()
    # A file nobody can read must not stop the plugin from loading.
    except (OSError, ValueError):
        return "unknown"
