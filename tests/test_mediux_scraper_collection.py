"""
Regression tests for MediuxScraper collection handling.

Covers the bug where scraping a movie collection whose name does not contain the
literal word "Collection" raised:
    UnboundLocalError: cannot access local variable 'year' ...
because collection artwork was mis-routed into the movie branch (which references
`year`, only set for individual-movie artwork).

Also covers graceful handling when a collection set contains incomplete movie
entries without losing the rest of the set.
"""

from unittest.mock import patch

import pytest

from models.options import Options
from scrapers.mediux_scraper import MediuxScraper


class _NoopCallbacks:
    """Every callback (debug/log/...) is a no-op that still evaluates its args."""

    def __getattr__(self, _name):
        return lambda *a, **k: None


def _make_scraper():
    # Avoid touching config.json / Plex; just exercise _process_set in isolation.
    with patch("core.config.Config.load", lambda self: None):
        scraper = MediuxScraper(url="test", callbacks=_NoopCallbacks())
    scraper.set_options(Options())  # defaults: no filters, no exclusions
    scraper.config.mediux_filters = ["collection_poster", "background", "movie_poster"]
    return scraper


def _asset(image_id, extension="jpg"):
    return {
        "id": image_id,
        "extension": extension,
        "language": "en",
        "width": 1000,
        "height": 1500,
    }


def _collection_poster_set(collection_name):
    """A minimal MediUX collectionSet payload consisting of a single collection poster."""
    return {
        "kind": "collectionSet",
        "id": 1,
        "title": "Set #1",
        "collection": {
            "id": 1,
            "title": collection_name,
            "year": 1962,
            "poster": _asset("img123"),
            "backdrop": None,
            "logo": None,
            "squareArt": None,
            "movies": [],
        },
    }


@pytest.mark.unit
def test_collection_without_word_collection_in_name_does_not_crash():
    # Regression: this used to raise UnboundLocalError on `year`.
    scraper = _make_scraper()
    scraper._process_set(_collection_poster_set("James Bond"))
    assert len(scraper.collection_artwork) == 1
    (key, assets), = scraper.collection_artwork.items()
    assert key[0] == "James Bond"
    assert len(assets) == 1
    assert assets[0]["file_type"] == "collection_poster"


@pytest.mark.unit
def test_collection_with_word_collection_in_name_still_works():
    scraper = _make_scraper()
    scraper._process_set(_collection_poster_set("James Bond Collection"))
    assert len(scraper.collection_artwork) == 1
    (key, _assets), = scraper.collection_artwork.items()
    assert key[0] == "James Bond Collection"


def _collection_set_with_mixed_movies():
    """A collection of two movies with posters plus one entry without artwork."""
    return {
        "kind": "collectionSet",
        "id": 2,
        "title": "Set #2",
        "collection": {
            "id": 1,
            "title": "Example Collection",
            "year": 1994,
            "poster": _asset("img-collection"),
            "backdrop": None,
            "logo": None,
            "squareArt": None,
            "movies": [
                {
                    "id": 101,
                    "title": "First Movie",
                    "year": 1994,
                    "poster": _asset("img-first"),
                    "backdrop": None,
                    "logo": None,
                    "squareArt": None,
                    "thumb": None,
                },
                {
                    "id": 999,
                    "title": "Movie Without Artwork",
                    "year": 1994,
                    "poster": None,
                    "backdrop": None,
                    "logo": None,
                    "squareArt": None,
                    "thumb": None,
                },
                {
                    "id": 102,
                    "title": "Second Movie",
                    "year": 1995,
                    "poster": _asset("img-second"),
                    "backdrop": None,
                    "logo": None,
                    "squareArt": None,
                    "thumb": None,
                },
            ],
        },
    }


@pytest.mark.unit
def test_movie_without_artwork_in_collection_is_skipped_without_losing_the_set():
    scraper = _make_scraper()
    scraper._process_set(_collection_set_with_mixed_movies())
    assert [key[0] for key in scraper.movie_artwork] == ["First Movie", "Second Movie"]
    assert len(scraper.collection_artwork) == 1
    assert scraper.errored == 0