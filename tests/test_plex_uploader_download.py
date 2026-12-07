"""Tests that URL artwork is downloaded by the uploader and sent to Plex as bytes.

Plex used to be handed the artwork URL and left to fetch it. ThePosterDB now answers Plex's own
fetcher with a Cloudflare challenge, a 403 that Plex reports back as a 502, while the browser
session the scrapers use is let through. So the uploader downloads the image itself and uploads
the bytes, and Plex never sees the URL.
"""

import threading

import pytest
import requests

from models.options import Options
from plex.plex_uploader import PlexUploader
from utils import soup_utils

ASSET_URL = "https://theposterdb.com/api/assets/768906&_cb=1796631853"
IMAGE = b"\x89PNG\r\n\x1a\n poster bytes"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("core.retry.time.sleep", lambda *a: None)
    monkeypatch.setattr("plex.plex_uploader.time.sleep", lambda *a: None)


class _Field:
    def __init__(self, name, locked):
        self.name = name
        self.locked = locked


class _Target:
    """Minimal stand-in for a plexapi Movie that records how each upload was called."""

    def __init__(self):
        self.labels = []
        self.fields = [_Field("thumb", False), _Field("art", False)]
        self.librarySectionTitle = "Movies"
        self.calls = []

    def uploadPoster(self, url=None, filepath=None):
        self.calls.append(("poster", url, filepath))

    def uploadArt(self, url=None, filepath=None):
        self.calls.append(("art", url, filepath))

    def addLabel(self, label):
        self.labels.append(str(label))

    def removeLabel(self, label, *args):
        self.labels = [existing for existing in self.labels if str(existing) != str(label)]

    def reload(self):
        pass


def _uploader(target, artwork, artwork_type="Poster", artwork_id="PID:"):
    uploader = PlexUploader(target, artwork_type, artwork_id)
    uploader.set_options(Options())
    uploader.set_artwork(artwork)
    uploader.set_description("Breeder (2026)")
    uploader.retry_attempts = 3
    uploader.retry_backoff = 1
    return uploader


def _url_artwork():
    return {"id": 768906, "url": ASSET_URL, "source": "theposterdb"}


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(f"{status} error", response=response)


@pytest.mark.unit
def test_url_artwork_is_downloaded_and_sent_to_plex_as_bytes(monkeypatch):
    downloaded = []

    def download(url):
        downloaded.append(url)
        return IMAGE

    monkeypatch.setattr("plex.plex_uploader.download_image", download)
    target = _Target()

    result = _uploader(target, _url_artwork()).upload_to_plex()

    assert "updated in Movies" in result
    assert downloaded == [ASSET_URL]
    assert target.calls == [("poster", None, IMAGE)]


@pytest.mark.unit
def test_a_background_is_sent_as_bytes_too(monkeypatch):
    monkeypatch.setattr("plex.plex_uploader.download_image", lambda url: IMAGE)
    target = _Target()

    result = _uploader(target, _url_artwork(), "Background", "BID:").upload_to_plex()

    assert "updated in Movies" in result
    assert target.calls == [("art", None, IMAGE)]


@pytest.mark.unit
def test_an_uploaded_file_is_sent_from_its_path_without_a_download(monkeypatch):
    def download(url):
        raise AssertionError("an uploaded file must not be downloaded")

    monkeypatch.setattr("plex.plex_uploader.download_image", download)
    target = _Target()
    artwork = {"id": "Upload", "path": "/temp/poster.jpg", "checksum": "abc123", "source": "Upload"}

    result = _uploader(target, artwork).upload_to_plex()

    assert "updated in Movies" in result
    assert target.calls == [("poster", None, "/temp/poster.jpg")]


@pytest.mark.unit
def test_a_refused_download_fails_at_once_and_leaves_plex_alone(monkeypatch):
    attempts = []

    def download(url):
        attempts.append(url)
        raise _http_error(403)

    monkeypatch.setattr("plex.plex_uploader.download_image", download)
    target = _Target()

    result = _uploader(target, _url_artwork()).upload_to_plex()

    assert "Failed to update Poster in Movies" in result
    assert "403" in result
    assert len(attempts) == 1
    assert target.calls == []
    assert target.labels == []


@pytest.mark.unit
def test_a_download_that_times_out_is_tried_again(monkeypatch):
    attempts = []

    def download(url):
        attempts.append(url)
        if len(attempts) < 3:
            raise requests.exceptions.Timeout("slow")
        return IMAGE

    monkeypatch.setattr("plex.plex_uploader.download_image", download)
    target = _Target()

    result = _uploader(target, _url_artwork()).upload_to_plex()

    assert "updated in Movies" in result
    assert len(attempts) == 3
    assert target.calls == [("poster", None, IMAGE)]


class _Response:
    def __init__(self, status_code, content=b""):
        self.status_code = status_code
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _http_error(self.status_code)


@pytest.mark.unit
def test_download_image_uses_the_scraper_session(monkeypatch):
    monkeypatch.setattr(soup_utils, "_sessions", threading.local())
    sessions_used = []

    def get(self, url, **kwargs):
        sessions_used.append(self)
        return _Response(200, IMAGE)

    monkeypatch.setattr(soup_utils.requests.Session, "get", get)

    assert soup_utils.download_image(ASSET_URL) == IMAGE
    assert sessions_used == [soup_utils._session()]
    assert soup_utils._session().headers["User-Agent"] == soup_utils.BROWSER_HEADERS["User-Agent"]


@pytest.mark.unit
def test_download_image_raises_on_an_error_status(monkeypatch):
    monkeypatch.setattr(soup_utils, "_sessions", threading.local())
    monkeypatch.setattr(soup_utils.requests.Session, "get", lambda self, url, **kwargs: _Response(403))

    with pytest.raises(requests.exceptions.HTTPError):
        soup_utils.download_image(ASSET_URL)
