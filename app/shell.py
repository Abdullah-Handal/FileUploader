"""Handing a URL or a folder to whatever the desktop uses to open it.

The pywebview build reached these through a JavaScript bridge. The Pake window
has no such bridge -- it is a separate process drawing a page over HTTP -- so
the page asks the server instead, and both entry points share the code here.
"""

from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
# A console helper started from a windowed app flashes a black box on Windows.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0


def copy_text(text: str) -> None:
    """Put text on the clipboard with the system's own tool. Raises OSError.

    The page tries navigator.clipboard first; this is the fallback for windows
    where that is unavailable -- the Pake window among them.
    """
    if IS_WINDOWS:
        commands = [["clip"]]
        missing = "clip.exe is missing from PATH."
    else:
        commands = [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"]]
        missing = "No clipboard tool found (install wl-clipboard or xclip)."

    # UTF-8 rather than the console codepage: what gets copied is a short
    # ASCII link, for which the two are identical, and guessing the codepage
    # wrongly would corrupt the one thing this exists to hand over.
    payload = text.encode("utf-8", "replace")
    for command in commands:
        try:
            subprocess.run(command, input=payload, check=True, timeout=5, creationflags=_NO_WINDOW)
            return
        except (OSError, subprocess.SubprocessError):
            continue
    raise OSError(missing)


def open_url(url: str) -> None:
    """Open a link in the real browser rather than inside the app window."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("Not a URL.")
    webbrowser.open(url)


def reveal(folder: Path) -> None:
    """Show a directory in the system file manager."""
    folder.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        # Hands the folder to Explorer without spawning a shell.
        os.startfile(folder)  # noqa: S606 - a directory this app owns
    else:
        subprocess.Popen(["xdg-open", str(folder)])
