import re, requests
from typing import Optional, Any, Callable
from core.config import Config
from core import globals
from models.options import Options
from models.callbacks import ProcessingCallbacks
from core.exceptions import ScraperException
from core.enums import ScraperSource, FileType
from core.constants import MEDIUX_API_BASE_URL, MEDIUX_IMG_BASE_URL
from models.artwork_types import MovieArtworkDict, TVArtworkDict, CollectionArtworkDict
from utils.utils import _plural

class MediuxScraper:

    def __init__(self, url: str, callbacks: Optional[ProcessingCallbacks]) -> None:
        self.soup: Optional[Any] = None
        self.url: str = url
        self.title: Optional[str] = None
        self.author: Optional[str] = None
        self.options: Options = Options()
        self.config: Config = Config()
        self.callbacks: Optional[ProcessingCallbacks] = callbacks
        self.config.load()
        self.exclusions: int = 0
        self.filtered: int = 0
        self.skipped: int = 0
        self.errored: int = 0
        self.total: int = 0

        self.movie_artwork: MovieArtworkDict = {}
        self.tv_artwork: TVArtworkDict = {}
        self.collection_artwork: CollectionArtworkDict = {}


    # Set options - otherwise will use defaults of False
    def set_options(self, options: Options) -> None:
        self.options = options

    def _fetch_json(self, endpoint: str) -> Optional[dict]:
        """Fetch JSON from api.mediux.io; returns None on 404, raises ScraperException on other errors."""
        url = f"{MEDIUX_API_BASE_URL}{endpoint}"
        try:
            response = requests.get(url, timeout=15)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            raise ScraperException(f"Can't scrape from MediUX ({url}): {str(e)}") from e

    def _resolve_url_payload(self) -> dict:
        """Parse the MediUX URL and fetch the corresponding API data object."""
        match = re.search(r"mediux\.io/(sets|boxsets)/(\d+)", self.url)
        if not match:
            raise ScraperException(f"Invalid MediUX URL: {self.url}")

        resource_type, resource_id = match.group(1), match.group(2)

        if resource_type == "boxsets":
            payload = self._fetch_json(f"/boxsets/{resource_id}")
            if not payload or "data" not in payload:
                raise ScraperException(f"Boxset #{resource_id} not found on MediUX.")
            return payload["data"]

        # For /sets/{id}, check unified endpoint first, then typed endpoints
        for endpoint in (
            f"/show-set/{resource_id}",
            f"/movie-set/{resource_id}",
            f"/collection-set/{resource_id}",
        ):
            payload = self._fetch_json(endpoint)
            if payload and "data" in payload:
                return payload["data"]

        raise ScraperException(f"Set #{resource_id} not found on MediUX.")

    @staticmethod
    def _build_set_title(set_data: dict) -> str:
        """Build a human-readable title matching the legacy scraper format."""
        kind = set_data.get("kind")
        if kind == "showSet" and set_data.get("show"):
            show = set_data["show"]
            title = show.get("title")
            year = show.get("year")
            return f"{title} ({year})" if year else title
        if kind == "movieSet" and set_data.get("movie"):
            movie = set_data["movie"]
            title = movie.get("title")
            year = movie.get("year")
            return f"{title} ({year})" if year else title
        if kind == "collectionSet" and set_data.get("collection"):
            return set_data["collection"]["title"]
        return set_data.get("title") or f"Set #{set_data.get('id', 'Unknown')}"
    
    def scrape(self) -> None:
        self.callbacks.debug("Running mediux_scraper.scrape")
        try:
            data = self._resolve_url_payload()
            kind = data.get("kind")

            if kind == "boxset":
                self.title = data.get("title") or f"Boxset #{data.get('id')}"
                self.author = (data.get("creator") or {}).get("username", "Unknown")
                sets = data.get("sets") or []
                if not sets:
                    raise ScraperException("No set data found in MediUX boxset.")
                self.callbacks.log(f"🔄 {self.title} • {self.author} | Processing {len(sets)} set{_plural(len(sets))} in boxset")
                self.callbacks.debug(f"Obtained {len(sets)} set{_plural(len(sets))} from Boxset '{self.title}' by '{self.author}'")
                self.callbacks.progress(0, 1, "Collecting assets from MediUX boxset", "main")                
                collected = 0
                for n, set_data in enumerate(sets, 1):
                    if globals.cancel_scrape:
                        break
                    self.callbacks.progress(n, len(sets), f"Collecting assets from MediUX boxset • {n} of {len(sets)} set{_plural(len(sets))} • {collected} asset{_plural(collected)} collected", "main")
                    self._process_set(set_data)
                    movies = sum(len(v) for v in self.movie_artwork.values())
                    collections = sum(len(v) for v in self.collection_artwork.values())
                    shows = sum(len(v) for v in self.tv_artwork.values())
                    collected = movies + shows + collections
                    self.callbacks.debug(
                        f"Processed {n} out of {len(sets)} sets. Collected {movies} movie, "
                        f"{collections} collection and {shows} TV show assets so far, skipped {self.skipped}"
                    )
            elif kind in ("showSet", "movieSet", "collectionSet"):
                self.title = self._build_set_title(data)
                self.author = (data.get("creator") or {}).get("username", "Unknown")
                self._process_set(data)

            else:
                raise ScraperException("No poster data found in MediUX set or boxset.")

            self.skipped = self.exclusions + self.filtered + self.errored

            if self.errored > 0:
                self.callbacks.debug(f"⚠️ Encountered errors scraping {self.errored} artwork items from {self.url}")
            if self.skipped > 0:
                self.callbacks.debug(f"⏩ Skipped {self.skipped} assets(s) out of {self.total} based on exclusions ({self.exclusions}), filters ({self.filtered}) or errors ({self.errored}).")
            if self.collection_artwork:
                num_assets = sum(len(v) for v in self.collection_artwork.values())
                num_items = len(self.collection_artwork)
                self.callbacks.debug(f"✅ Included {num_assets} collection asset{_plural(num_assets)} for {num_items} collection{_plural(num_items)}:")
                self.callbacks.debug(self.collection_artwork)
            if self.movie_artwork:
                num_assets = sum(len(v) for v in self.movie_artwork.values())
                num_items = len(self.movie_artwork)
                self.callbacks.debug(f"✅ Included {num_assets} movie asset{_plural(num_assets)} for {num_items} movie{_plural(num_items)}:")
                self.callbacks.debug(self.movie_artwork)
            if self.tv_artwork:
                num_assets = sum(len(v) for v in self.tv_artwork.values())
                num_items = len(self.tv_artwork)
                self.callbacks.debug(f"✅ Included {num_assets} TV show asset{_plural(num_assets)} for {num_items} TV show{_plural(num_items)}:")
                self.callbacks.debug(self.tv_artwork)
            

        except ScraperException:
            raise
        except Exception as e:
            raise ScraperException(f"Can't scrape from MediUX: {str(e)}") from e

    def _is_included(self, index: int, file_type: str, image_stub: str, label: str, season: Optional[int] = None, episode: Optional[int] = None,) -> bool:
        """Apply filter and exclusion checks and emit matching debug logs."""
        if not ((self.options.has_no_filters() and file_type in self.config.mediux_filters) or self.options.has_filter(file_type)):
            self.filtered += 1
            self.callbacks.debug(f"{index}. ⏩ Skipping {file_type.replace('_', ' ')} for {label} based on filters.")
            return False

        if self.options.is_excluded(image_stub, season, episode):
            self.exclusions += 1
            self.callbacks.debug(f"{index}. ⏩ Skipping {file_type.replace('_', ' ')} for {label} based on exclusions.")
            return False

        self.callbacks.debug(f"{index}. ✅ Including {file_type.replace('_', ' ')} for {label}.")
        return True

    def _build_asset_url(self, asset: dict) -> str:
        return f"{MEDIUX_IMG_BASE_URL}/{asset['id']}.{asset['extension']}"

    def _extract_movie_assets(self, movie: dict, author: Optional[str], next_idx: Callable) -> None:
        tmdb_id = int(movie.get("id")) if movie.get("id") else None
        title = movie.get("title", "Unknown")
        year = int(movie["year"]) if movie.get("year") else None
        movie_key = (title, year, tmdb_id, author, ScraperSource.MEDIUX.value)
        year_suffix = f" ({year})" if year else ""

        movie_slots = [
            ("poster", FileType.MOVIE_POSTER.value),
            ("backdrop", FileType.BACKGROUND.value),
            ("squareArt", FileType.SQUARE_ART.value),
        ]

        for slot_key, file_type in movie_slots:
            asset = movie.get(slot_key)
            if not asset:
                continue
            idx = next_idx()
            image_stub = asset["id"]
            if self._is_included(idx, file_type, image_stub, f"'{title}{year_suffix}'"):
                self.movie_artwork.setdefault(movie_key, []).append({
                    "url": self._build_asset_url(asset),
                    "id": image_stub,
                    "file_type": file_type,
                    "updated": asset.get("updatedAt", "1999-01-01T00:00:00.000Z")
                })
    
    def _process_set(self, set_data: dict) -> None:
        """
        Process a single showSet, movieSet, or collectionSet object.
        """
        kind = set_data.get("kind")
        author = (set_data.get("creator") or {}).get("username") or self.author
        asset_idx = 0

        def next_idx() -> int:
            nonlocal asset_idx
            asset_idx += 1
            self.total += 1
            return asset_idx

        if kind == "showSet":
            show = set_data.get("show") or {}
            tmdb_id = int(show.get("id")) if show.get("id") else None
            show_name = show.get("title", "Unknown")
            year = int(show["year"]) if show.get("year") else None
            year_suffix = f" ({year})" if year else ""
            show_key = (show_name, year, tmdb_id, author, ScraperSource.MEDIUX.value)
            tv_sq_art = 0

            show_slots = [
                ("poster", FileType.SHOW_COVER.value, "Cover"),
                ("backdrop", FileType.BACKGROUND.value, "Backdrop"),
                ("squareArt", FileType.SQUARE_ART.value, None)
            ]
            for slot_key, file_type, season_label in show_slots:
                asset = show.get(slot_key)
                if not asset:
                    continue
                idx = next_idx()
                image_stub = asset["id"]
                label = f"'{show_name}{year_suffix}'"
                if self._is_included(idx, file_type, image_stub, label):
                    if slot_key == "squareArt":
                        season_label = f"SquareArt_{tv_sq_art}"
                        tv_sq_art += 1
                    self.tv_artwork.setdefault(show_key, []).append({
                        "season": season_label,
                        "episode": None,
                        "url": self._build_asset_url(asset),
                        "id": image_stub,
                        "file_type": file_type,
                        "updated": asset.get("updatedAt", "1999-01-01T00:00:00.000Z")
                    })

            for s in show.get("seasons", []):
                season_num = s.get("seasonNumber")
                for slot_key, file_type in (
                    ("poster", FileType.SEASON_COVER.value),
                    ("backdrop", FileType.BACKGROUND.value)
                ):
                    asset = s.get(slot_key)
                    if not asset:
                        continue
                    idx = next_idx()
                    image_stub = asset["id"]
                    label = f"'{show_name}{year_suffix}', Season {season_num}"
                    if self._is_included(idx, file_type, image_stub, label, season=season_num):
                        self.tv_artwork.setdefault(show_key, []).append({
                            "season": season_num,
                            "episode": "Cover" if slot_key == "poster" else None,
                            "url": self._build_asset_url(asset),
                            "id": image_stub,
                            "file_type": file_type,
                            "updated": asset.get("updatedAt", "1999-01-01T00:00:00.000Z")
                        })

                for ep in s.get("episodes", []):
                    asset = ep.get("titlecard")
                    if not asset:
                        continue
                    ep_num = ep.get("episodeNumber")
                    idx = next_idx()
                    image_stub = asset["id"]
                    label = f"'{show_name}{year_suffix}', Season {season_num}, Episode {ep_num}"
                    if self._is_included(idx, FileType.TITLE_CARD.value, image_stub, label, season=season_num, episode=ep_num):
                        self.tv_artwork.setdefault(show_key, []).append({
                            "season": season_num,
                            "episode": ep_num,
                            "url": self._build_asset_url(asset),
                            "id": image_stub,
                            "file_type": FileType.TITLE_CARD.value,
                            "updated": asset.get("updatedAt", "1999-01-01T00:00:00.000Z")
                        })

        elif kind == "movieSet":
            movie = set_data.get("movie") or {}
            self._extract_movie_assets(movie, author, next_idx)

        elif kind == "collectionSet":
            collection = set_data.get("collection") or {}
            col_title = collection.get("title", "Unknown")
            col_key = (col_title, author, ScraperSource.MEDIUX.value)
            col_slots = [
                ("poster", FileType.COLLECTION_POSTER.value),
                ("backdrop", FileType.BACKGROUND.value),
                ("squareArt", FileType.SQUARE_ART.value),
            ]

            for slot_key, file_type in col_slots:
                asset = collection.get(slot_key)
                if not asset:
                    continue
                idx = next_idx()
                image_stub = asset["id"]
                if self._is_included(idx, file_type, image_stub, f"'{col_title}'"):
                    self.collection_artwork.setdefault(col_key, []).append({
                        "url": self._build_asset_url(asset),
                        "id": image_stub,
                        "file_type": file_type,
                        "updated": asset.get("updatedAt", "1999-01-01T00:00:00.000Z")
                    })

            for movie in collection.get("movies", []):
                self._extract_movie_assets(movie, author, next_idx)
