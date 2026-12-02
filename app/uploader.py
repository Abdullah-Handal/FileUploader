"""The one share the window is watching, and the record of finished ones.

The uploading itself lives in ``app.hosts``; this module runs it on a background
thread and keeps the state the page polls for.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pyzipper

from app import hosts, paths, shortener
from app.hosts import UploadError

HISTORY_LIMIT = 30


def human_size(num_bytes) -> str:
    if not num_bytes:
        return "0 B"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


# Bytes copied per step while packing; also how often a cancel is noticed.
CHUNK = 1024 * 1024


@dataclass
class Job:
    """The share currently in flight, as the window needs to see it."""

    state: str = "idle"  # idle | packing | uploading | shortening | done | error | cancelled
    name: str = ""
    sent: int = 0
    total: int = 0
    link: str = ""
    direct: str = ""
    lifetime: str = hosts.DEFAULT
    error: str = ""
    alias_rejected: bool = False
    attempt: int = 1
    # When the link went live, so a reopened window counts down from then.
    finished_at: float = 0.0
    protected: bool = False
    revision: int = 0
    cancel_requested: bool = False

    def as_dict(self) -> dict:
        host = hosts.HOSTS.get(self.lifetime)
        percent = round(self.sent / self.total * 100, 1) if self.total else 0.0
        return {
            "state": self.state,
            "name": self.name,
            "sent": self.sent,
            "total": self.total,
            "percent": percent,
            "sent_text": human_size(self.sent),
            "total_text": human_size(self.total),
            "link": self.link,
            "direct": self.direct,
            "lifetime": self.lifetime,
            "lifetime_label": host.label if host else self.lifetime,
            "hours": host.hours if host else 72,
            "origin": host.origin if host else "",
            "error": self.error,
            "alias_rejected": self.alias_rejected,
            "attempt": self.attempt,
            "attempts": hosts.ATTEMPTS,
            "finished_at": self.finished_at,
            "protected": self.protected,
            "revision": self.revision,
        }


BUSY = ("packing", "uploading", "shortening")


def _sources(items) -> list[tuple[Path, str]]:
    """Normalise what start() was given into (file, name inside a zip) pairs.

    A folder contributes every file under it, named relative to the folder's
    parent so the zip opens to that folder.
    """
    if isinstance(items, (str, Path)):
        items = [items]
    pairs = []
    for item in items:
        path, arcname = (Path(item[0]), item[1]) if isinstance(item, tuple) else (Path(item), None)
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and not child.is_symlink():
                    pairs.append((child, child.relative_to(path.parent).as_posix()))
        elif path.is_file():
            pairs.append((path, arcname or path.name))
        else:
            raise UploadError(f"No such file: {path}")
    if not pairs:
        raise UploadError("There is nothing in that folder to share.")
    return pairs


class Registry:
    """Holds the active job, safely across threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job = Job()

    def snapshot(self) -> dict:
        with self._lock:
            return self._job.as_dict()

    def busy(self) -> bool:
        with self._lock:
            return self._busy()

    def _busy(self) -> bool:
        return self._job.state in BUSY

    def _set(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self._job, key, value)
            self._job.revision += 1

    def _check_cancel(self) -> None:
        with self._lock:
            if self._job.cancel_requested:
                raise hosts.Cancelled("Cancelled.")

    def reset(self) -> None:
        """Forget a finished share. One still running is left alone: its thread
        would carry on writing into the fresh job and mark it done."""
        with self._lock:
            if not self._busy():
                self._job = Job()

    def cancel(self) -> bool:
        """Stop the running share at its next step. False if none is running."""
        with self._lock:
            if not self._busy():
                return False
            self._job.cancel_requested = True
            self._job.revision += 1
            return True

    def start(self, items, alias="", lifetime=hosts.DEFAULT, cleanup=None, password="", bundle="") -> None:
        """Begin a share in the background. Raises if one is already running.

        ``items`` is a file, a folder, or a list of either (or of (file, name in
        the zip) pairs). One file without a password goes up as it is; anything
        else is packed into one zip first, encrypted when there is a password.
        ``cleanup`` is a private temporary folder holding the sources -- the copy
        a browser-mode upload has to make -- removed when the share ends. Files
        picked natively, and saved text snippets, are left alone.
        """
        host = hosts.get(lifetime)
        sources = _sources(items)
        pack = len(sources) > 1 or bool(password)

        size = sum(path.stat().st_size for path, _ in sources)
        # A zip can come out smaller than its contents, so only a file sent as
        # it is can be refused up front; a packed one is checked once built.
        if not pack and size > host.max_bytes:
            raise UploadError(
                f"That file is {human_size(size)} — too big for a {host.label} link "
                f"({host.origin} accepts {host.max_label})."
            )
        if pack:
            name = bundle or (sources[0][0].name + ".zip" if len(sources) == 1 else "files.zip")
        else:
            name = sources[0][0].name

        with self._lock:
            # Checked under the same lock that claims the job, so two requests
            # can never both start one.
            if self._busy():
                raise UploadError("An upload is already running.")
            self._job = Job(
                state="packing" if pack else "uploading",
                name=name,
                total=size,
                lifetime=lifetime,
                protected=bool(password),
            )

        threading.Thread(
            target=self._run,
            args=(sources, name, pack, password, alias, lifetime, cleanup),
            name="share",
            daemon=True,
        ).start()

    def retry_alias(self, alias) -> None:
        """Shorten the already-uploaded file at a different alias.

        Kept separate from start() so a rejected alias never costs a second
        upload of what might be several gigabytes.
        """
        with self._lock:
            if self._busy():
                raise UploadError("A link is already being made.")
            direct = self._job.direct
            name = self._job.name
            lifetime = self._job.lifetime
            if not direct:
                raise UploadError("Nothing has been uploaded yet.")
            self._job.state = "shortening"
            self._job.alias_rejected = False
            self._job.error = ""
            self._job.revision += 1
        threading.Thread(
            target=self._shorten_step,
            args=(direct, alias, name, lifetime),
            name="shorten",
            daemon=True,
        ).start()

    def keep_direct(self) -> None:
        """Give up on a short link and use the host's own one."""
        with self._lock:
            if self._busy() or not self._job.direct:
                raise UploadError("Nothing has been uploaded yet.")
            direct, name, lifetime = self._job.direct, self._job.name, self._job.lifetime
        self._finish(direct, direct, name, lifetime, error="")

    def _pack(self, sources, name, password, folder: Path) -> Path:
        """Write the sources into one zip, reporting progress, honouring cancel."""
        target = folder / name
        self._set(state="packing", sent=0)
        kind = pyzipper.AESZipFile if password else pyzipper.ZipFile
        options = {"encryption": pyzipper.WZ_AES} if password else {}
        done = 0
        with kind(target, "w", compression=pyzipper.ZIP_DEFLATED, compresslevel=1, **options) as archive:
            if password:
                archive.setpassword(password.encode("utf-8"))
            for path, arcname in sources:
                with path.open("rb") as src, archive.open(arcname, "w", force_zip64=True) as out:
                    while chunk := src.read(CHUNK):
                        self._check_cancel()
                        out.write(chunk)
                        done += len(chunk)
                        self._set(sent=done)
        return target

    def _run(self, sources, name, pack, password, alias, lifetime, cleanup) -> None:
        def progress(sent, total):
            self._check_cancel()
            self._set(sent=sent, total=total)

        def retrying(attempt):
            self._set(attempt=attempt, sent=0)

        work = Path(tempfile.mkdtemp(prefix="fileuploader-")) if pack else None
        try:
            if pack:
                path = self._pack(sources, name, password, work)
                host = hosts.get(lifetime)
                size = path.stat().st_size
                if size > host.max_bytes:
                    raise UploadError(
                        f"Packed, it is {human_size(size)} — too big for a {host.label} link "
                        f"({host.origin} accepts {host.max_label})."
                    )
                self._set(state="uploading", sent=0, total=size)
            else:
                path = sources[0][0]
            direct = hosts.send(path, lifetime, on_progress=progress, on_retry=retrying)
        except hosts.Cancelled:
            self._set(state="cancelled", error="", cancel_requested=False)
            return
        except Exception as exc:  # noqa: BLE001 - the host's reason is the useful part
            self._set(state="error", error=str(exc))
            return
        finally:
            for folder in (work, cleanup):
                if folder:
                    shutil.rmtree(folder, ignore_errors=True)

        self._set(direct=direct, state="shortening")
        self._shorten_step(direct, alias, name, lifetime)

    def _shorten_step(self, direct, alias, name, lifetime) -> None:
        try:
            link = shortener.shorten(direct, alias)
        except shortener.AliasTakenError as exc:
            # The file is up: keep its link in the history now, so leaving this
            # screen cannot lose it. A short link made later replaces the entry.
            remember(name, direct, direct, lifetime)
            self._set(state="error", error=str(exc), alias_rejected=True)
            return
        except Exception as exc:  # noqa: BLE001
            # The file is up; a failed shortening must not lose the direct link.
            self._finish(direct, direct, name, lifetime, error=f"Could not shorten: {exc}")
            return
        self._finish(link, direct, name, lifetime, error="")

    def _finish(self, link, direct, name, lifetime, error) -> None:
        # History first: the page reloads it the moment it sees "done".
        remember(name, link, direct, lifetime)
        self._set(state="done", link=link, alias_rejected=False, error=error, finished_at=time.time())


registry = Registry()


# --------------------------------------------------------------------------- history


def _read_history() -> list:
    try:
        data = json.loads(paths.history_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def remember(name, link, direct, lifetime) -> None:
    """Record a finished share so the link survives closing the window."""
    # One upload, one row: a short link made after the long one replaces it.
    entries = [e for e in _read_history() if not (isinstance(e, dict) and e.get("direct") == direct)]
    entries.insert(
        0,
        {
            "name": name,
            "link": link,
            "direct": direct,
            "lifetime": lifetime,
            "created": int(time.time()),
        },
    )
    del entries[HISTORY_LIMIT:]
    _write_history(entries)


def _write_history(entries: list) -> None:
    try:
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        paths.history_file().write_text(json.dumps(entries, indent=2), encoding="utf-8")
    except OSError:
        pass  # history is a convenience; never fail a share over it


def forget(link: str, created: int) -> bool:
    """Drop one entry from the history. False if it was not there."""
    entries = _read_history()
    kept = [e for e in entries if not (isinstance(e, dict) and e.get("link") == link and e.get("created") == created)]
    if len(kept) == len(entries):
        return False
    _write_history(kept)
    return True


def clear_history() -> None:
    _write_history([])


def sweep_temp(max_age_hours: float = 12) -> int:
    """Remove temporary copies a killed run left behind. Returns how many.

    Only folders older than any upload could take, so a second running copy
    of the app never loses the file it is sending.
    """
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for folder in Path(tempfile.gettempdir()).glob("fileuploader-*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder)
                removed += 1
        except OSError:
            continue
    return removed


def history() -> list:
    """Recent shares, newest first, each marked expired or not."""
    now = int(time.time())
    entries = []
    for raw in _read_history():
        # A hand-edited or half-written file must not take the list down with it.
        if not isinstance(raw, dict) or not isinstance(raw.get("link"), str):
            continue
        entry = dict(raw)
        host = hosts.HOSTS.get(entry.get("lifetime"))
        hours = host.hours if host else 72
        try:
            created = int(entry.get("created", 0))
        except (TypeError, ValueError):
            created = 0
        entry["expires"] = created + hours * 3600
        entry["expired"] = now > entry["expires"]
        entries.append(entry)
    return entries
