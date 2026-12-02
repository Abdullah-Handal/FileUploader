"""HTTP API for the window.

The window is a webview pointed at this server on loopback, so these routes are
the only thing standing between the page and the upload machinery in ``app``.
"""

from __future__ import annotations

import io
import re
import secrets
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import segno

from app import hosts, paths, shell, shortener, uploader
from app.uploader import registry

app = FastAPI(title="FileUploader", docs_url=None, redoc_url=None)

LOOPBACK = {"127.0.0.1", "localhost"}


@app.middleware("http")
async def own_page_only(request: Request, call_next):
    """Answer only the page this server serves.

    Loopback keeps other machines out, but not other web pages: any site open in
    the browser can POST here, and one that rebinds its DNS name to 127.0.0.1
    can read the answers too. /api/share uploads whatever path it is handed, so
    either would let a website publish this machine's files. A rebound name
    still arrives as its own Host, and a foreign page as its own Origin.
    """
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    if urlsplit("//" + host).hostname not in LOOPBACK or (
        origin is not None and urlsplit(origin).netloc != host
    ):
        return JSONResponse({"detail": "Forbidden."}, status_code=403)
    return await call_next(request)


# Long enough for a passphrase, short enough that nobody pastes a file in.
Password = Field(default="", max_length=200)


class ShareRequest(BaseModel):
    path: str = ""
    paths: list[str] = []
    alias: str = ""
    lifetime: str = hosts.DEFAULT
    password: str = Password


class TextRequest(BaseModel):
    text: str = Field(min_length=1)
    filename: str = ""
    alias: str = ""
    lifetime: str = hosts.DEFAULT
    password: str = Password


class StagedRequest(BaseModel):
    batch: str
    alias: str = ""
    lifetime: str = hosts.DEFAULT
    password: str = Password
    bundle: str = ""


class BatchRequest(BaseModel):
    batch: str


class ForgetRequest(BaseModel):
    link: str
    created: int


class CopyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4096)


class AliasRequest(BaseModel):
    alias: str = ""


class OpenRequest(BaseModel):
    url: str = Field(min_length=1)


# Windows opens these as devices, whatever the extension: "con.txt" is the console.
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_filename(raw: str) -> str:
    """Reduce user input to a bare filename that cannot escape its directory."""
    name = Path((raw or "").strip().replace("\\", "/")).name
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "", name)[:120].strip(". ")
    if name.split(".")[0].strip().upper() in _RESERVED:
        name = "_" + name
    return name


def safe_relpath(raw: str) -> str:
    """A path inside a dropped folder, each part reduced by safe_filename."""
    parts = [safe_filename(part) for part in (raw or "").replace("\\", "/").split("/")]
    return "/".join(part for part in parts if part)


_BATCH = re.compile(r"^[a-f0-9]{16,32}$")


def _batch_dir(batch: str) -> Path:
    """The private folder a browser-mode upload stages its files in."""
    if not _BATCH.match(batch or ""):
        raise HTTPException(400, "Bad batch id.")
    return Path(tempfile.gettempdir()) / f"fileuploader-{batch}"


def _bundle_name(raw: str) -> str:
    name = safe_filename(raw)
    if not name:
        return ""
    return name if name.lower().endswith(".zip") else name + ".zip"


def _check(alias: str, lifetime: str) -> None:
    if lifetime not in hosts.HOSTS:
        raise HTTPException(400, f"Lifetime must be one of {', '.join(hosts.ORDER)}.")
    complaint = shortener.check_alias(alias.strip())
    if complaint:
        raise HTTPException(400, complaint)


@app.post("/api/share")
async def share(request: ShareRequest) -> dict:
    """Share a file already on this machine, by path, without copying it."""
    _check(request.alias, request.lifetime)
    items = request.paths or ([request.path] if request.path else [])
    if not items:
        raise HTTPException(400, "Pick a file first.")
    # One folder shared on its own is named after the folder.
    one_folder = len(items) == 1 and Path(items[0]).is_dir()
    try:
        registry.start(
            items,
            request.alias.strip(),
            request.lifetime,
            password=request.password,
            bundle=_bundle_name(Path(items[0]).name) if one_folder else "",
        )
    except hosts.UploadError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/share-text")
async def share_text(request: TextRequest) -> dict:
    """Turn pasted text into a .txt file, keep it, and share it."""
    _check(request.alias, request.lifetime)

    name = safe_filename(request.filename) or "note"
    if not name.lower().endswith(".txt"):
        name += ".txt"

    folder = paths.texts_dir()
    folder.mkdir(parents=True, exist_ok=True)

    # Don't overwrite an earlier snippet that happens to share a name.
    stem = name[: -len(".txt")]
    destination = folder / name
    counter = 1
    while destination.exists():
        destination = folder / f"{stem}({counter}).txt"
        counter += 1

    destination.write_text(request.text, encoding="utf-8")

    try:
        registry.start(destination, request.alias.strip(), request.lifetime, password=request.password)
    except hosts.UploadError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "saved_to": str(destination)}


@app.post("/api/share-upload")
async def share_upload(
    request: Request, name: str = "", alias: str = "", lifetime: str = hosts.DEFAULT, password: str = ""
) -> dict:
    """Share a file sent through the page, as the raw request body.

    Used when a file was dropped onto the window, or when there is no native
    picker to get a path from -- which is always, in the Pake window. Picking
    natively takes /api/share and copies nothing.

    The body goes straight to disk as it arrives. A multipart form would be
    spooled to one temporary file by the parser and then copied to another,
    needing twice a 4 GB file's size in free space and stalling the server for
    the copy.
    """
    _check(alias, lifetime)
    if len(password) > 200:
        raise HTTPException(400, "That password is too long.")
    if registry.busy():
        raise HTTPException(409, "An upload is already running.")

    host = hosts.HOSTS[lifetime]
    too_big = HTTPException(
        413, f"That file is too big for a {host.label} link ({host.origin} accepts {host.max_label})."
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > host.max_bytes:
        raise too_big

    temp_dir = Path(tempfile.mkdtemp(prefix="fileuploader-"))
    destination = temp_dir / (safe_filename(name) or "upload.bin")
    try:
        written = 0
        with destination.open("wb") as out:
            async for chunk in request.stream():
                written += len(chunk)
                if written > host.max_bytes:
                    raise too_big
                out.write(chunk)
        registry.start(destination, alias.strip(), lifetime, cleanup=temp_dir, password=password)
    except BaseException as exc:  # includes the sender going away mid-file
        shutil.rmtree(temp_dir, ignore_errors=True)
        if isinstance(exc, hosts.UploadError):
            raise HTTPException(400, str(exc)) from exc
        raise
    return {"ok": True}


@app.post("/api/stage")
async def stage(request: Request, batch: str, path: str, lifetime: str = hosts.DEFAULT) -> dict:
    """Receive one file of a several-file or folder share, as the raw body.

    The page sends each file here, then calls /api/share-staged to pack and
    share them all. Kept to the chosen lifetime's limit in total.
    """
    _check("", lifetime)
    if registry.busy():
        raise HTTPException(409, "An upload is already running.")
    folder = _batch_dir(batch)
    relative = safe_relpath(path)
    if not relative:
        raise HTTPException(400, "Bad file name.")
    limit = hosts.HOSTS[lifetime].max_bytes
    folder.mkdir(exist_ok=True)
    already = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())

    destination = folder / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        written = 0
        with destination.open("wb") as out:
            async for chunk in request.stream():
                written += len(chunk)
                if already + written > limit:
                    raise HTTPException(413, f"Together these files are more than {hosts.HOSTS[lifetime].max_label}.")
                out.write(chunk)
    except BaseException:  # includes the sender going away mid-file
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return {"ok": True}


@app.post("/api/share-staged")
async def share_staged(request: StagedRequest) -> dict:
    """Pack and share every file staged under one batch."""
    _check(request.alias, request.lifetime)
    folder = _batch_dir(request.batch)
    files = sorted(f for f in folder.rglob("*") if f.is_file()) if folder.is_dir() else []
    if not files:
        raise HTTPException(400, "No files arrived.")
    items = [(f, f.relative_to(folder).as_posix()) for f in files]
    try:
        registry.start(
            items,
            request.alias.strip(),
            request.lifetime,
            cleanup=folder,
            password=request.password,
            bundle=_bundle_name(request.bundle),
        )
    except hosts.UploadError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/unstage")
async def unstage(request: BatchRequest) -> dict:
    """Drop the files of a several-file share the page gave up on."""
    shutil.rmtree(_batch_dir(request.batch), ignore_errors=True)
    return {"ok": True}


@app.post("/api/new-batch")
async def new_batch() -> dict:
    return {"batch": secrets.token_hex(12)}


@app.post("/api/cancel")
async def cancel() -> dict:
    """Stop the running share; it ends in the "cancelled" state."""
    if not registry.cancel():
        raise HTTPException(409, "Nothing is uploading.")
    return {"ok": True}


@app.post("/api/use-direct")
async def use_direct() -> dict:
    """Skip the short link and keep the host's own link."""
    try:
        registry.keep_direct()
    except hosts.UploadError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.get("/api/qr")
async def qr(url: str) -> Response:
    """The link as a QR code, for opening it on a phone."""
    if not url.startswith(("https://", "http://")) or len(url) > 2048:
        raise HTTPException(400, "Not a link.")
    # A standalone SVG: the inline flavour has no xmlns, and <img> then shows nothing.
    out = io.BytesIO()
    segno.make(url, error="m").save(out, kind="svg", scale=6, border=2, dark="#000", light="#fff")
    return Response(out.getvalue(), media_type="image/svg+xml")


@app.post("/api/copy")
async def copy(request: CopyRequest) -> dict:
    """Put text on the clipboard, for windows where the page cannot."""
    try:
        shell.copy_text(request.text)
    except OSError as exc:
        raise HTTPException(500, str(exc)) from exc
    return {"ok": True}


@app.post("/api/retry-alias")
async def retry_alias(request: AliasRequest) -> dict:
    """Re-shorten the file that is already uploaded, at a different alias."""
    complaint = shortener.check_alias(request.alias.strip())
    if complaint:
        raise HTTPException(400, complaint)
    try:
        registry.retry_alias(request.alias.strip())
    except hosts.UploadError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.get("/api/status")
async def status() -> dict:
    return registry.snapshot()


@app.post("/api/reset")
async def reset() -> dict:
    registry.reset()
    return {"ok": True}


@app.get("/api/history")
async def get_history() -> dict:
    return {"entries": uploader.history()}


@app.post("/api/history/forget")
async def forget(request: ForgetRequest) -> dict:
    if not uploader.forget(request.link, request.created):
        raise HTTPException(404, "That link is not in the history.")
    return {"ok": True}


@app.post("/api/history/clear")
async def clear_history() -> dict:
    uploader.clear_history()
    return {"ok": True}


@app.post("/api/open")
async def open_external(request: OpenRequest) -> dict:
    """Open a finished link outside the app window.

    The Pake window has no JavaScript bridge to the host, so the page routes
    external links back through here rather than through ``window.open``.
    """
    try:
        shell.open_url(request.url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(500, f"Could not open the link: {exc}") from exc
    return {"ok": True}


@app.post("/api/reveal")
async def reveal_texts() -> dict:
    """Show the saved-text folder in the system file manager."""
    try:
        shell.reveal(paths.texts_dir())
    except OSError as exc:
        raise HTTPException(500, f"Could not open the folder: {exc}") from exc
    return {"ok": True}


@app.get("/api/config")
async def config() -> dict:
    return {
        "lifetimes": [
            {
                "id": host_id,
                "label": hosts.HOSTS[host_id].label,
                "max_bytes": hosts.HOSTS[host_id].max_bytes,
                "max_label": hosts.HOSTS[host_id].max_label,
                "origin": hosts.HOSTS[host_id].origin,
                "direct": hosts.HOSTS[host_id].direct,
            }
            for host_id in hosts.ORDER
        ],
        "default": hosts.DEFAULT,
        "alias_rule": shortener.ALIAS_RULE,
        "texts_dir": str(paths.texts_dir()),
    }


# Mounted last so the API routes above win.
if paths.web_dir().is_dir():
    app.mount("/", StaticFiles(directory=paths.web_dir(), html=True), name="web")
