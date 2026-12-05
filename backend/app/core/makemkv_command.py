"""The command that starts makemkvcon for a configured MakeMKV path.

The MakeMKV Flatpak exports one launcher, ``com.makemkv.MakeMKV``, and that
launcher starts the GUI (``makemkv``), not ``makemkvcon``; any arguments go to
the GUI. makemkvcon inside the Flatpak is reached through ``flatpak run
--command=makemkvcon``.

* ``--die-with-parent`` ties the sandbox to that ``flatpak run`` process:
  without it, terminating or killing the process Engram started (a cancelled
  rip, a timed-out probe) leaves makemkvcon running inside the sandbox.
* The sandbox sees only the host folders it has been granted. A path it hasn't
  been granted is created in the sandbox's private storage instead, so a rip to
  an ungranted staging folder would seem to succeed and lose its output. Each
  run therefore grants (``--filesystem=``, for that run only) every host path
  the command reads or writes.
"""

import os
from collections.abc import Iterable

from app.core.security import executable_basename_allowed

FLATPAK_APP_ID = "com.makemkv.MakeMKV"


def source_paths(source_spec: str) -> list[str]:
    """The host paths a makemkvcon source reads: a ``file:`` folder or ISO.

    ``dev:`` and ``disc:`` sources are drives, which the Flatpak reaches
    through its device permission.
    """
    if source_spec.startswith("file:"):
        return [source_spec[len("file:") :]]
    return []


def _filesystem_option(path: str) -> str:
    """``--filesystem=`` for one host path.

    flatpak reads what follows a ``:`` as an access mode (``:ro``,
    ``:create``), and ``\\`` may be read as an escape, so a path containing
    either can't be granted as written. Refusing it is the safe side: running
    without the grant would put the output in the sandbox's private storage.
    """
    absolute = os.path.abspath(path)
    if ":" in absolute or "\\" in absolute:
        raise ValueError(
            f"The MakeMKV Flatpak can't be given access to {path!r}: "
            "flatpak can't grant a path containing ':' or '\\'."
        )
    return f"--filesystem={absolute}"


def makemkvcon_argv(makemkv_path: str, paths: Iterable[str] = ()) -> list[str]:
    """Return the argv prefix that runs makemkvcon for ``makemkv_path``.

    The Flatpak's exported launcher (wherever it is installed) becomes a
    ``flatpak run`` of the Flatpak's makemkvcon, granted ``paths``: every host
    file or folder the command reads or writes. Any other path is makemkvcon
    itself, and ``paths`` is ignored.

    Raises:
        ValueError: for the Flatpak, if a path can't be granted.
    """
    if not executable_basename_allowed(makemkv_path, (FLATPAK_APP_ID,)):
        return [makemkv_path]
    grants = [_filesystem_option(p) for p in dict.fromkeys(paths)]
    return [
        "flatpak",
        "run",
        "--die-with-parent",
        *grants,
        "--command=makemkvcon",
        FLATPAK_APP_ID,
    ]
