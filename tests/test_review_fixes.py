"""The fixes and features from the 2026-12-02 review, one test (or two) each."""

import dataclasses
import io
import os
import time

import pytest
import pyzipper

import desktop
from app import hosts, shell, shortener, uploader
from app.uploader import registry
from tests.test_upload import wait_done


def _zip_names(data: bytes, password: str = "") -> dict:
    with pyzipper.AESZipFile(io.BytesIO(data)) as archive:
        if password:
            archive.setpassword(password.encode())
        return {name: archive.read(name) for name in archive.namelist()}


def _wait_state(*states, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = registry.snapshot()
        if job["state"] in states:
            return job
        time.sleep(0.02)
    raise AssertionError(f"never reached {states}: {registry.snapshot()['state']}")


# 1 -------------------------------------------------------------------------
def test_history_is_written_before_done_is_announced(tmp_path, monkeypatch):
    """The page reloads history the moment it sees "done"."""
    seen = []
    real = uploader.remember
    monkeypatch.setattr(uploader, "remember", lambda *a: (seen.append(registry.snapshot()["state"]), real(*a)))
    source = tmp_path / "a.txt"
    source.write_text("hi")
    registry.start(source, lifetime="3h")
    wait_done()
    assert seen == ["shortening"]
    assert uploader.history()[0]["name"] == "a.txt"


# 2 -------------------------------------------------------------------------
def test_done_carries_when_the_link_went_live(tmp_path):
    source = tmp_path / "a.txt"
    source.write_text("hi")
    before = time.time()
    registry.start(source, lifetime="3h")
    job = wait_done()
    assert before <= job["finished_at"] <= time.time()


# 3 -------------------------------------------------------------------------
def test_closing_the_window_waits_for_a_running_share(monkeypatch):
    answers = iter([True, True, False])
    monkeypatch.setattr(registry, "busy", lambda: next(answers))
    naps = []
    monkeypatch.setattr(desktop.time, "sleep", naps.append)
    desktop._finish_running_share()
    assert len(naps) == 2


# 4 / 8 ---------------------------------------------------------------------
def test_an_upload_can_be_cancelled(tmp_path, monkeypatch):
    def slow_send(path, host_id, on_progress=None, on_retry=None):
        for sent in range(1, 1000):
            on_progress(sent, 1000)
            time.sleep(0.01)
        return "https://host.example/x"

    monkeypatch.setattr(hosts, "send", slow_send)
    source = tmp_path / "a.bin"
    source.write_bytes(b"x" * 10)
    registry.start(source, lifetime="3h")
    _wait_state("uploading")
    assert registry.cancel() is True
    assert _wait_state("cancelled", "done")["state"] == "cancelled"
    assert uploader.history() == []


def test_packing_can_be_cancelled_and_leaves_no_temp_copy(tmp_path, monkeypatch, offline):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(uploader, "CHUNK", 1)
    real_check = registry._check_cancel
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        if calls["n"] == 5:
            registry.cancel()
        real_check()

    monkeypatch.setattr(registry, "_check_cancel", check)
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("hello world")
    b.write_text("more")
    registry.start([a, b], lifetime="3h")
    assert _wait_state("cancelled", "done", "error")["state"] == "cancelled"
    assert offline == []
    assert not list((tmp_path / "tmp").glob("fileuploader-*"))


def test_cancel_endpoint_needs_a_running_share(client):
    assert client.post("/api/cancel").status_code == 409


# 5 -------------------------------------------------------------------------
def test_a_dropped_connection_is_retried(tmp_path, monkeypatch):
    from tests.test_hosts import real_send

    attempts = []

    def flaky(path, on_progress):
        attempts.append(1)
        if len(attempts) < 3:
            raise hosts.NetworkError("Could not reach the host: reset")
        return "https://o.uguu.se/a.txt"

    monkeypatch.setattr(hosts, "RETRY_PAUSE", (0, 0))
    monkeypatch.setitem(hosts.HOSTS, "3h", dataclasses.replace(hosts.HOSTS["3h"], send=flaky))
    told = []
    sample = tmp_path / "a.txt"
    sample.write_text("hi")
    assert real_send(sample, "3h", on_retry=told.append) == "https://o.uguu.se/a.txt"
    assert told == [2, 3]


def test_a_refusal_is_not_retried(tmp_path, monkeypatch):
    from tests.test_hosts import real_send

    attempts = []

    def refuses(path, on_progress):
        attempts.append(1)
        raise hosts.UploadError("temp.sh refused the upload: too big")

    monkeypatch.setitem(hosts.HOSTS, "3h", dataclasses.replace(hosts.HOSTS["3h"], send=refuses))
    sample = tmp_path / "a.txt"
    sample.write_text("hi")
    with pytest.raises(hosts.UploadError):
        real_send(sample, "3h")
    assert len(attempts) == 1


# 6 -------------------------------------------------------------------------
def test_old_temp_copies_are_swept(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    old, fresh, other = tmp_path / "fileuploader-old", tmp_path / "fileuploader-new", tmp_path / "unrelated"
    for folder in (old, fresh, other):
        folder.mkdir()
        (folder / "big.bin").write_bytes(b"x")
    day_ago = time.time() - 24 * 3600
    os.utime(old, (day_ago, day_ago))
    os.utime(other, (day_ago, day_ago))
    assert uploader.sweep_temp() == 1
    assert not old.exists() and fresh.exists() and other.exists()


# 7 -------------------------------------------------------------------------
def test_a_rejected_name_keeps_the_uploaded_link(tmp_path, monkeypatch):
    def taken(url, alias=""):
        if alias == "taken1":
            raise shortener.AliasTakenError("That name is taken. Try another.")
        return "https://ulvis.net/" + (alias or "rnd")

    monkeypatch.setattr(shortener, "shorten", taken)
    source = tmp_path / "a.txt"
    source.write_text("hi")
    registry.start(source, "taken1", lifetime="3h")
    job = wait_done()
    assert job["alias_rejected"]
    # Saved already, so closing the window here loses nothing.
    assert [e["link"] for e in uploader.history()] == ["https://host.example/a.txt"]

    registry.retry_alias("better1")
    wait_done()
    # The short link replaces the long one: one upload, one row.
    assert [e["link"] for e in uploader.history()] == ["https://ulvis.net/better1"]


def test_keeping_the_long_link(tmp_path, monkeypatch, client):
    monkeypatch.setattr(shortener, "shorten", lambda url, alias="": (_ for _ in ()).throw(
        shortener.AliasTakenError("That name is taken. Try another.")))
    source = tmp_path / "a.txt"
    source.write_text("hi")
    registry.start(source, "taken1", lifetime="3h")
    wait_done()
    assert client.post("/api/use-direct").status_code == 200
    job = registry.snapshot()
    assert job["state"] == "done" and job["link"] == "https://host.example/a.txt" and job["finished_at"]


# 9 -------------------------------------------------------------------------
def test_more_lifetimes_are_offered(client):
    labels = [entry["label"] for entry in client.get("/api/config").json()["lifetimes"]]
    assert labels == ["1 hour", "3 hours", "1 day", "3 days", "6 days"]


class _Reply:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._payload, self.text = status, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError
        return self._payload


def test_tmpfiles_sends_its_expiry_and_reads_the_link(tmp_path, monkeypatch):
    sent = {}

    def post(url, fields, on_progress):
        sent.update(fields)
        return _Reply(200, {"status": "success", "data": {"url": "https://tmpfiles.org/abc/a.txt"}})

    monkeypatch.setattr(hosts, "_post", post)
    sample = tmp_path / "a.txt"
    sample.write_text("hi")
    assert hosts._upload_tmpfiles(86400)(sample, None) == "https://tmpfiles.org/abc/a.txt"
    assert sent["expire"] == "86400"


def test_filebin_posts_the_raw_file_into_a_new_bin(tmp_path, monkeypatch):
    seen = {}

    def post(url, data, headers, timeout):
        seen["url"], seen["body"] = url, data.read(-1)
        return _Reply(201)

    monkeypatch.setattr("requests.post", post)
    sample = tmp_path / "my file.txt"
    sample.write_text("hi")
    url = hosts._upload_filebin(sample, None)
    assert url == seen["url"] and url.startswith("https://filebin.net/fu") and url.endswith("/my%20file.txt")
    assert seen["body"] == b"hi"

    monkeypatch.setattr("requests.post", lambda *a, **k: _Reply(403, text="bin is locked"))
    with pytest.raises(hosts.UploadError):
        hosts._upload_filebin(sample, None)


# 10 ------------------------------------------------------------------------
def test_qr_code_of_a_link(client):
    response = client.get("/api/qr", params={"url": "https://ulvis.net/abc"})
    assert response.status_code == 200 and response.headers["content-type"] == "image/svg+xml"
    # Without the namespace an <img> draws nothing at all.
    assert 'xmlns="http://www.w3.org/2000/svg"' in response.text
    assert client.get("/api/qr", params={"url": "javascript:alert(1)"}).status_code == 400


# 11 ------------------------------------------------------------------------
def test_several_files_go_up_as_one_zip(tmp_path, offline):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("A")
    b.write_text("B")
    registry.start([a, b], lifetime="3h")
    assert wait_done()["state"] == "done"
    [(name, data, _)] = offline
    assert name == "files.zip"
    assert _zip_names(data) == {"a.txt": b"A", "b.txt": b"B"}
    assert a.exists() and b.exists(), "picked files must never be deleted"


def test_a_folder_is_zipped_under_its_own_name(tmp_path, offline, client):
    folder = tmp_path / "Holiday"
    (folder / "day1").mkdir(parents=True)
    (folder / "day1" / "beach.jpg").write_bytes(b"jpg")
    (folder / "notes.txt").write_text("n")
    assert client.post("/api/share", json={"paths": [str(folder)], "lifetime": "3h"}).status_code == 200
    assert wait_done()["state"] == "done"
    [(name, data, _)] = offline
    assert name == "Holiday.zip"
    assert _zip_names(data) == {"Holiday/day1/beach.jpg": b"jpg", "Holiday/notes.txt": b"n"}


def test_files_staged_through_the_page_are_shared_together(tmp_path, offline, client, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    batch = client.post("/api/new-batch").json()["batch"]
    for path, body in (("Trip/a.txt", b"A"), ("Trip/sub/../../../evil.txt", b"E")):
        response = client.post("/api/stage", params={"batch": batch, "path": path, "lifetime": "3h"}, content=body)
        assert response.status_code == 200, response.text
    response = client.post("/api/share-staged", json={"batch": batch, "lifetime": "3h", "bundle": "Trip"})
    assert response.status_code == 200, response.text
    assert wait_done()["state"] == "done"
    [(name, data, _)] = offline
    assert name == "Trip.zip"
    # The ".." parts were dropped, so nothing lands outside the batch folder.
    assert set(_zip_names(data)) == {"Trip/a.txt", "Trip/sub/evil.txt"}
    assert not list(tmp_path.glob("fileuploader-*")), "the staged copies were left behind"


def test_a_made_up_batch_id_is_refused(client):
    response = client.post("/api/stage", params={"batch": "../../etc", "path": "a"}, content=b"x")
    assert response.status_code == 400


# 12 ------------------------------------------------------------------------
def test_a_password_gives_an_encrypted_zip(tmp_path, offline):
    source = tmp_path / "secret.txt"
    source.write_text("top secret")
    registry.start(source, lifetime="3h", password="Pa55word")
    assert wait_done()["state"] == "done"
    [(name, data, _)] = offline
    assert name == "secret.txt.zip"
    with pytest.raises(RuntimeError):
        _zip_names(data)  # no password, no contents
    assert _zip_names(data, "Pa55word") == {"secret.txt": b"top secret"}


def test_text_can_be_password_protected(client, offline):
    response = client.post("/api/share-text", json={"text": "hi", "filename": "n", "lifetime": "3h", "password": "pw"})
    assert response.status_code == 200
    assert wait_done()["state"] == "done"
    [(name, data, _)] = offline
    assert name == "n.txt.zip" and _zip_names(data, "pw") == {"n.txt": b"hi"}


# 13 ------------------------------------------------------------------------
def test_history_entries_can_be_removed_and_cleared(client):
    uploader.remember("a.txt", "https://s/a", "https://h/a", "3h")
    uploader.remember("b.txt", "https://s/b", "https://h/b", "3h")
    entries = client.get("/api/history").json()["entries"]
    assert all(e["expires"] > time.time() for e in entries)
    target = next(e for e in entries if e["name"] == "a.txt")
    assert client.post("/api/history/forget", json={"link": target["link"], "created": target["created"]}).status_code == 200
    assert [e["name"] for e in client.get("/api/history").json()["entries"]] == ["b.txt"]
    assert client.post("/api/history/clear").status_code == 200
    assert client.get("/api/history").json()["entries"] == []


# 14 ------------------------------------------------------------------------
def test_the_app_can_copy_for_a_window_without_clipboard(client, monkeypatch):
    copied = []
    monkeypatch.setattr(shell, "copy_text", copied.append)
    assert client.post("/api/copy", json={"text": "https://ulvis.net/abc"}).status_code == 200
    assert copied == ["https://ulvis.net/abc"]
