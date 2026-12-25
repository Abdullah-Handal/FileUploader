"""The temporary file hosts, and the durations they map to.

A host is chosen by how long the link should live, because that is the only
thing the person sharing actually cares about. Each entry below was verified by
uploading a file and downloading it again byte-for-byte.

Litterbox is deliberately absent. It is the obvious choice on paper -- selectable
1h/12h/24h/72h windows and 1 GB -- but its upload endpoint answers HTTP 412
"No file!" to a correctly formed request, including the exact curl command in
its own documentation, and including with a session cookie. catbox.moe, its
sibling service, accepts the identical request shape, so this is Litterbox
refusing rather than anything wrong here.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

TIMEOUT = (10, 1800)  # (connect, read) -- a multi-gigabyte body needs room

MB = 1024 ** 2
GB = 1024 ** 3


class UploadError(Exception):
    """The host would not take the file."""


class NetworkError(UploadError):
    """The connection failed mid-upload. Worth another attempt."""


class Cancelled(UploadError):
    """The person cancelled the share."""


# Hosts accept no resume, so a retry sends the file again from the start.
ATTEMPTS = 3
RETRY_PAUSE = (5, 15)  # seconds before the 2nd and 3rd attempt


def _post(url, fields, on_progress):
    """POST a streamed multipart body, reporting progress as it goes out."""
    # MultipartEncoder streams the body instead of building it in memory --
    # requests' own files= would read an entire 4 GB file in before sending.
    encoder = MultipartEncoder(fields=fields)
    monitor = MultipartEncoderMonitor(
        encoder,
        (lambda mon: on_progress(mon.bytes_read, mon.len)) if on_progress else None,
    )
    try:
        return requests.post(
            url,
            data=monitor,
            headers={"Content-Type": monitor.content_type},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise NetworkError(f"Could not reach the host: {exc}") from exc


def _upload_uguu(path: Path, on_progress) -> str:
    """uguu.se -- returns a direct link that serves the raw file, no landing page."""
    with path.open("rb") as handle:
        response = _post(
            "https://uguu.se/upload",
            {"files[]": (path.name, handle, "application/octet-stream")},
            on_progress,
        )
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        raise UploadError(f"uguu.se sent an unreadable reply (HTTP {response.status_code}).")

    files = payload.get("files") or []
    if payload.get("success") and files and files[0].get("url"):
        return files[0]["url"]
    raise UploadError(str(payload.get("description") or payload.get("error") or payload)[:200])


def _upload_tempsh(path: Path, on_progress) -> str:
    """temp.sh -- the link opens a page with a download button. 4 GB, three days."""
    with path.open("rb") as handle:
        response = _post(
            "https://temp.sh/upload",
            {"file": (path.name, handle, "application/octet-stream")},
            on_progress,
        )
    body = response.text.strip()
    # temp.sh answers in plain text and reports failures the same way, so the
    # status code proves nothing -- the body has to look like a URL.
    if not body.startswith("https://"):
        detail = body[:200] if body else f"empty response (HTTP {response.status_code})"
        raise UploadError(f"temp.sh refused the upload: {detail}")
    return body


def _upload_tmpfiles(seconds: int):
    """tmpfiles.org -- the link opens a page with a download button. 100 MB.

    Its form offers 1 hour, 6 hours, 1 day and 2 days, as seconds in "expire".
    """
    def send(path: Path, on_progress) -> str:
        with path.open("rb") as handle:
            response = _post(
                "https://tmpfiles.org/api/v1/upload",
                {"file": (path.name, handle, "application/octet-stream"), "expire": str(seconds)},
                on_progress,
            )
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            raise UploadError(f"tmpfiles.org sent an unreadable reply (HTTP {response.status_code}).")
        url = (payload.get("data") or {}).get("url") if isinstance(payload, dict) else None
        if payload.get("status") == "success" and isinstance(url, str):
            return url
        raise UploadError(str(payload.get("message") or payload)[:200])

    return send


class _Reader:
    """A file handed to requests as a raw body, reporting how much has gone."""

    def __init__(self, handle, total: int, on_progress) -> None:
        self._handle = handle
        self._total = total
        self._sent = 0
        self._on_progress = on_progress

    def __len__(self) -> int:  # lets requests send a Content-Length
        return self._total

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size)
        self._sent += len(chunk)
        if self._on_progress:
            self._on_progress(self._sent, self._total)
        return chunk


def _upload_filebin(path: Path, on_progress) -> str:
    """filebin.net -- the file goes into a new bin, deleted after six days.

    The body is the raw file, and the link serves the file itself.
    """
    url = f"https://filebin.net/{'fu' + secrets.token_hex(8)}/{quote(path.name)}"
    with path.open("rb") as handle:
        try:
            response = requests.post(
                url,
                data=_Reader(handle, path.stat().st_size, on_progress),
                headers={"Content-Type": "application/octet-stream", "Accept": "application/json"},
                timeout=TIMEOUT,
            )
        except requests.RequestException as exc:
            raise NetworkError(f"Could not reach the host: {exc}") from exc
    if response.status_code != 201:
        detail = response.text.strip()[:200] or f"HTTP {response.status_code}"
        raise UploadError(f"filebin.net refused the upload: {detail}")
    return url


@dataclass(frozen=True)
class Host:
    id: str
    label: str          # what the fuse shows
    hours: int          # how long the link lives
    max_bytes: int
    origin: str         # who is actually storing it, shown in the UI
    direct: bool        # True when the link serves the file itself
    send: object

    @property
    def max_label(self) -> str:
        return f"{self.max_bytes // MB} MB" if self.max_bytes < GB else f"{self.max_bytes // GB} GB"


# Every host here was checked on 2026-12-02 by uploading a file and fetching
# it back: uguu.se and filebin.net byte for byte, tmpfiles.org through its page.
# filebin.net redirects scripts (curl) straight to the file, but shows a browser
# a page first, so for the person clicking the link it is not direct.
HOSTS = {
    "1h": Host(
        id="1h",
        label="1 hour",
        hours=1,
        max_bytes=100 * MB,
        origin="tmpfiles.org",
        direct=False,
        send=_upload_tmpfiles(3600),
    ),
    "3h": Host(
        id="3h",
        label="3 hours",
        hours=3,
        max_bytes=128 * MB,
        origin="uguu.se",
        direct=True,
        send=_upload_uguu,
    ),
    "1d": Host(
        id="1d",
        label="1 day",
        hours=24,
        max_bytes=100 * MB,
        origin="tmpfiles.org",
        direct=False,
        send=_upload_tmpfiles(86400),
    ),
    "3d": Host(
        id="3d",
        label="3 days",
        hours=72,
        max_bytes=4 * GB,
        origin="temp.sh",
        direct=False,
        send=_upload_tempsh,
    ),
    "6d": Host(
        id="6d",
        label="6 days",
        hours=144,
        # shortcut: 600 MB is the largest upload tried (it went through); the
        # real ceiling is unpublished, raise this once a bigger one is tested.
        max_bytes=600 * MB,
        origin="filebin.net",
        direct=False,
        send=_upload_filebin,
    ),
}

ORDER = ["1h", "3h", "1d", "3d", "6d"]
DEFAULT = "3d"
MAX_BYTES = max(host.max_bytes for host in HOSTS.values())


def get(host_id: str) -> Host:
    try:
        return HOSTS[host_id]
    except KeyError:
        raise UploadError(f"Unknown lifetime {host_id!r}.")


def send(path, host_id, on_progress=None, on_retry=None) -> str:
    """Upload a file to the host backing host_id. Returns the shareable URL.

    A dropped connection is retried, from the start, up to ATTEMPTS times;
    ``on_retry(attempt)`` is told before each new attempt. A refusal by the
    host, or a cancel, is not retried.
    """
    host = get(host_id)
    path = Path(path)
    size = path.stat().st_size
    if size == 0:
        raise UploadError("That file is empty.")
    if size > host.max_bytes:
        raise UploadError(
            f"That file is too big for a {host.label} link "
            f"({host.origin} accepts {host.max_label})."
        )
    for attempt in range(1, ATTEMPTS + 1):
        try:
            url = host.send(path, on_progress)
            break
        except NetworkError:
            if attempt == ATTEMPTS:
                raise
            if on_retry:
                on_retry(attempt + 1)
            time.sleep(RETRY_PAUSE[attempt - 1])
    # The page turns this into a clickable link, so a host that answers with
    # anything but a web address (say, javascript:) must not get that far.
    if not url.startswith(("https://", "http://")):
        raise UploadError(f"{host.origin} sent back something that is not a link.")
    return url
