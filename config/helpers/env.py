"""Reading environment variables that were renamed."""

from __future__ import annotations

from decouple import UndefinedValueError, config


def renamed_bool(name: str, old_name: str, default: bool = False) -> bool:
    """The boolean env var ``name``, else its pre-rename ``old_name``, else ``default``.

    Lets a server that still sets only the old variable keep its behaviour after the rename.
    """
    for key in (name, old_name):
        try:
            return config(key, cast=bool)
        except UndefinedValueError:
            continue
    return default
