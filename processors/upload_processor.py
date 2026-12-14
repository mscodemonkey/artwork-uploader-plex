import os
from typing import Optional, Literal, Tuple, List, Any
from core.config import Config
from core.exceptions import CollectionNotFound, CollectionsNotSupported, MovieNotFound, ShowNotFound, PlexConnectorException
from core.enums import ScraperSource, MediaType
from core.exceptions import ScraperException
from core.constants import ARTWORK_ID_MAP, ARTWORK_TYPE_MAP, ARTWORK_FILENAME_MAP, KOMETA_OVERLAY_LABEL, DOCKER_KOMETA_ASSETS_PATH, DOCKER_KOMETA_TEMP_PATH
from models.options import Options
from plex.plex_connector import PlexConnector
from plex.plex_uploader import PlexUploader
from plexapi.exceptions import NotFound
from kometa.kometa_saver import KometaSaver
from utils import soup_utils
from utils.utils import is_numeric, get_path_parts, normalize_path, title_cleaner, _plural
from models.artwork_types import MovieArtwork, TVArtwork, CollectionArtwork, AnyArtwork
from models.callbacks import ProcessingCallbacks
from core import globals

class UploadProcessor:

    def __init__(self, plex: PlexConnector, callbacks: Optional[ProcessingCallbacks]) -> None:
        self.plex: PlexConnector = plex
        self.callbacks: ProcessingCallbacks = callbacks
        self.options: Options = Options()
        self.config: Config = Config()
        self.config.load()
        self._match_confirm_cache: dict = {}
        self.artist_assets: Optional[dict] = None  # {md5(asset url): asset id} for the artist being processed


    def set_options(self, options: Options) -> None:
        self.options = options
        self.local_assets: bool = self.options.local_assets or globals.config.plex_local_assets
        self.kometa: bool = self.options.kometa or globals.config.save_to_kometa
        self.kometa_auto_run: bool = globals.config.kometa_auto_run and not self.options.temp
        self.skip_locked: bool = self.options.skip_locked or globals.config.skip_locked_artwork
        requested_artist_updates: bool = self.options.allow_artist_updates or globals.config.allow_artist_updates
        # Artist updates read the artwork ID labels to tell our own artwork from a hand-set custom.
        # Without track_artwork_ids there are no fresh labels to read, and labels left behind by an
        # earlier tracked run would let a locked field be replaced on stale information.
        self.allow_artist_updates: bool = requested_artist_updates and self.config.track_artwork_ids
        if requested_artist_updates and not self.config.track_artwork_ids:
            self.callbacks.debug("allow_artist_updates has no effect while track_artwork_ids is off - without "
                     "artwork IDs there's no way to tell artwork we applied from artwork set by "
                     "hand, so locked items are all left alone.")

    def _resolve_tmdb_id(
            self,
            item_key: Tuple[str, Optional[int], Optional[int], Optional[str], str],
            poster_id: Optional[str],
            description: str,
            kind: Literal[MediaType.TV_SHOW, MediaType.MOVIE]
        ) -> Tuple[bool, Optional[int]]:
        """
        Resolve the TMDb ID once per item_key (show or movie) before matching it to the library.


        With local_library_matching enabled (the default), the title and year from the scrape are
        matched against an in-memory index of the Plex libraries first, so items that aren't in the
        library are skipped without any web request, and items that are get their TMDb ID from
        Plex's own guids. Only an ambiguous local match falls back to fetching the poster page.

        Returns (locally_matched, resolved_tmdb_id):
        - locally_matched is True when matched via PlexLibraryIndex (caller attaches confirm_match).
        - resolved_tmdb_id is the TMDb ID found locally or fetched from TPDb.
        """
        title, year, tmdb_id, author, source = item_key

        if tmdb_id or source != ScraperSource.THEPOSTERDB.value or not poster_id or poster_id == "Upload":
            return False, tmdb_id

        if self.config.local_library_matching and title:
            self.plex._initialize_index()
            status, match = self.plex._index.lookup(title, year, kind)
            if status == "not_found":
                if kind == MediaType.MOVIE:
                    raise MovieNotFound(f'{description} | Movie not available on Plex')
                raise ShowNotFound(f'{description} | Show not available on Plex')
            if status == "matched":
                resolved_id = match.get("tmdb_id")
                self.callbacks.debug(f"Matched '{title} ({year})' locally as TMDb ID '{resolved_id}'")
                return True, resolved_id
            self.callbacks.debug(f"'{title} ({year})' is ambiguous locally, fetching the poster page")

        resolved_id = self._fetch_tmdb_id_from_tpdb(title, year, poster_id, description)
        return False, resolved_id

    def _fetch_tmdb_id_from_tpdb(
            self,
            title: str,
            year: Optional[int],
            poster_id: str,
            description: str
        ) -> Optional[int]:
        """Fetch the poster page from ThePosterDB to read its TMDb ID (data-media-id), falling back
           to a local Plex title/year search if the page doesn't expose one."""
        poster_page_url = f"https://theposterdb.com/poster/{poster_id}"
        self.callbacks.debug(f"Fetching TMDb ID from '{poster_page_url}'")
        try:
            poster_page_soup = soup_utils.cook_soup(poster_page_url)
        except ScraperException as e:
            self.callbacks.debug(f"Unable to fetch TMDb ID due to error: {str(e)}")
            raise ScraperException(f"{description} | {str(e)}") from None
        try:
            tmdb_id = int(poster_page_soup.find('div', {"data-media-id": True})['data-media-id'])
            return tmdb_id
        except (KeyError, TypeError, ValueError) as e:
            self.callbacks.debug(f"Failed to extract TMDb ID from poster page, trying another way. Error was: {e}")
            _, tmdb_id, _, _ = self.plex.movie_or_show(title, year)
            self.callbacks.debug(f"Found TMDb ID '{tmdb_id}' for '{title}' using Plex search.")
            return tmdb_id

    def _artwork_matches_item(
            self,
            artwork: AnyArtwork,
            plex_item,
            kind: Literal[MediaType.TV_SHOW, MediaType.MOVIE]
        ) -> bool:
        """
        Called by the uploader/saver just before artwork is actually written, and only for
        locally-matched items: fetches the poster page once (cached per title) and checks the
        TPDb media id against the matched Plex item's guids, so a title-and-year match can never
        write another title's artwork. Skips, locked items and items not in the library never
        trigger this request.
        """
        cache_key = (kind, artwork.get("title"), artwork.get("year"), artwork.get("tmdb_id"))
        cached = self._match_confirm_cache.get(cache_key)
        if cached is not None:
            return cached
        poster_page_url = f"https://theposterdb.com/poster/{artwork.get('id')}"
        self.callbacks.debug(f"Confirming local match for '{artwork.get('title')}' from '{poster_page_url}'")
        try:
            poster_page_soup = soup_utils.cook_soup(poster_page_url)
        except ScraperException:
            raise
        try:
            tpdb_tmdb_id = int(poster_page_soup.find('div', {"data-media-id": True})['data-media-id'])
            matches = any(guid.id == f"tmdb://{tpdb_tmdb_id}" for guid in plex_item.guids)
        except (KeyError, TypeError, ValueError):
            matches = True  # No media id on the page - trust the local title and year match, same as the existing Plex-search fallback
        self._match_confirm_cache[cache_key] = matches
        return matches

    def process_collection_artwork(
            self,
            item_key: Tuple,
            artwork_list: List[CollectionArtwork]
        ) -> None:
        if not artwork_list:
            return

        title, author, source = item_key

        result = None
        description = f"{title} • {author}"

        if self.local_assets:
            if len(artwork_list) == 1:
                single_type = ARTWORK_TYPE_MAP.get(artwork_list[0].get("file_type"))
                raise CollectionsNotSupported(f'{description} | {single_type} not processed (collections are not supported in Plex local assets mode)')
            raise CollectionsNotSupported(f'{description} | {len(artwork_list)} items not processed (collections are not supported in Plex local assets mode)')
            
        
        try:
            collection_items, libraries = self.plex.find_collection(title)
            if not collection_items:
                collection_items, libraries = self.plex.find_collection(title, fuzzy=True)

        except PlexConnectorException as e:
            raise PlexConnectorException(f"Error searching Plex for {title}")
        except Exception as e:
            raise Exception from e

        if not collection_items:
            if len(artwork_list) == 1:
                single_type = ARTWORK_TYPE_MAP.get(artwork_list[0].get("file_type"))
                raise CollectionNotFound(f'{description} | {single_type} not processed (Collection not available on Plex)')
            raise CollectionNotFound(f'{description} | {len(artwork_list)} asset{_plural(len(artwork_list))} not processed (Collection not available on Plex)')

        self.callbacks.debug(f"Found collection '{title}' in {len(libraries)} librar{_plural(len(libraries), ending='ies')}.")

        for artwork in artwork_list:
            if globals.cancel_scrape:
                break
            artwork_type = ARTWORK_TYPE_MAP.get(artwork.get('file_type'))
            artwork_id = ARTWORK_ID_MAP.get(artwork.get('file_type'))
            for collection_item, library in zip(collection_items, libraries):
                artwork["title"] = title
                artwork["author"] = author
                artwork["source"] = source
                artwork["library"] = library
                artwork["media_type"] = MediaType.COLLECTION.value
                if hasattr(collection_item, "ratingKey"):
                    artwork["ratingKey"] = collection_item.ratingKey
                if self.kometa:
                    asset_folder = collection_item.title.replace("/", "").replace(":", "")
                    saver = KometaSaver(artwork_type, library)
                    saver.download_timeout = self.config.kometa_download_timeout
                    saver.retry_attempts = self.config.upload_retry_attempts
                    saver.retry_backoff = self.config.upload_retry_backoff_seconds
                    saver.set_artwork(artwork)
                    base_dir = (DOCKER_KOMETA_TEMP_PATH if self.options.temp else DOCKER_KOMETA_ASSETS_PATH) if globals.docker else getattr(globals.config, "temp_dir" if self.options.temp else "kometa_base", None)
                    saver.dest_dir = os.path.join(base_dir, library, asset_folder)
                    self.callbacks.debug(f"Destination directory is {saver.dest_dir}")
                    saver.dest_file_name = ARTWORK_FILENAME_MAP.get(artwork.get('file_type'), 'poster')
                    saver.dest_file_ext = ".jpg"
                    saver.set_description(description)
                    saver.set_options(self.options)
                    result = saver.save_to_kometa()
                    if result.startswith("✅"):
                        artwork["status"] = "new"
                    elif result.startswith("♻️"):
                        artwork["status"] = "updated"                    

                else:
                    uploader = PlexUploader(collection_item, artwork_type, artwork_id)
                    uploader.set_artwork(artwork)
                    uploader.track_artwork_ids = self.config.track_artwork_ids
                    uploader.reset_overlay = self.config.reset_overlay
                    uploader.skip_locked = self.skip_locked
                    uploader.allow_artist_updates = self.allow_artist_updates
                    uploader.artist_assets = self.artist_assets
                    uploader.retry_attempts = self.config.upload_retry_attempts
                    uploader.retry_backoff = self.config.upload_retry_backoff_seconds
                    uploader.set_description(description)
                    uploader.set_options(self.options)
                    result = uploader.upload_to_plex()
                self.callbacks.log(message=result)
                self.callbacks.record_result(result=result, artwork=artwork if self.kometa_auto_run else None, count_asset=False, library=library)
            self.callbacks.assets(1)
            self.callbacks.advance_task(1, description)

    def process_movie_artwork(
            self,
            item_key: Tuple[str, Optional[int], Optional[int], Optional[str], str],
            artwork_list: List[MovieArtwork]
        ) -> None:
        if not artwork_list:
            return

        title, year, tmdb_id, author, source = item_key
        year = self.options.year or year
        description = f"{title} ({year}) • {author}"

        # Since the TPDb scraper doesn't fetch the TMDb ID up front for each poster, we resolve it here
        any_poster_id = next(
            (a.get("id") for a in artwork_list if a.get("id") and a.get("id") != "Upload"),
            None
        )
        locally_matched, resolved_tmdb_id = self._resolve_tmdb_id(item_key, any_poster_id, description, MediaType.MOVIE)
        tmdb_id = resolved_tmdb_id or tmdb_id
        lookup_key = (title, year, tmdb_id, author, source)
        
        result = None
        
        try:
            media_info: Optional[Tuple[str, Tuple[str, ...]]] = None
            if source == ScraperSource.THEPOSTERDB.value and artwork_list[0].get("media_folder"):
                media_info = (
                    artwork_list[0]["media_folder"],
                    artwork_list[0].get("media_file", ())
                )
            movie_items, libraries = self.plex.find_in_library(MediaType.MOVIE, lookup_key, media_info=media_info)
        except PlexConnectorException as e:
            raise PlexConnectorException(str(e))
        except Exception as e:
            raise Exception from e

        if not movie_items:
            if len(artwork_list) == 1:
                single_type = ARTWORK_TYPE_MAP.get(artwork_list[0].get("file_type"))
                raise MovieNotFound(f"{description} | {single_type} not processed (Movie not available on Plex)")
            raise MovieNotFound(f"{description} | {len(artwork_list)} asset{_plural(len(artwork_list))} not processed (Movie not available on Plex)")

        self.callbacks.debug(f"Found TMDb ID '{tmdb_id}' in {len(libraries)} librar{_plural(len(libraries), ending='ies')}.")

        normalized_mappings = [{
            "plex_path": normalize_path(mapping.get("plex_path", "")),
            "app_path": normalize_path(mapping.get("app_path", ""))
        } for mapping in globals.config.path_mappings] if self.local_assets else []

        for artwork in artwork_list:
            if globals.cancel_scrape:
                break
            for movie_item, library in zip(movie_items, libraries):
                artwork_type = ARTWORK_TYPE_MAP.get(artwork.get('file_type'))
                artwork_id = ARTWORK_ID_MAP.get(artwork.get('file_type'))
                artwork["title"] = title
                artwork["year"] = year
                artwork["tmdb_id"] = tmdb_id
                artwork["author"] = author
                artwork["source"] = source
                artwork["library"] = library
                artwork["media_type"] = MediaType.MOVIE.value
                if movie_item.title != artwork["title"]:
                    artwork["alt_title"] = movie_item.title
                if hasattr(movie_item, "ratingKey"):
                    artwork["ratingKey"] = movie_item.ratingKey
                if hasattr(movie_item, "labels"):
                    item_labels = [str(label) for label in movie_item.labels]
                    artwork["overlay"] = KOMETA_OVERLAY_LABEL in item_labels

                # Use the actual movie title from Plex in case it differs from the artwork title (if it's a foreign title, etc.)
                alt_title = artwork.get("alt_title", None)
                desc = description.replace(artwork["title"], alt_title) if alt_title else description
                movie_path = os.path.dirname(normalize_path(movie_item.locations[0]))

                if self.local_assets or self.kometa:

                    saver = KometaSaver(artwork_type, library)
                    saver.download_timeout = self.config.kometa_download_timeout
                    saver.retry_attempts = self.config.upload_retry_attempts
                    saver.retry_backoff = self.config.upload_retry_backoff_seconds
                    saver.set_artwork(artwork)

                    if self.local_assets:
                        remapped = False
                        for mapping in normalized_mappings:
                            if mapping["plex_path"] in movie_path:
                                self.callbacks.debug(f"Replacing {mapping["plex_path"]} for {mapping["app_path"]}")
                                original_path = movie_path
                                movie_path = movie_path.replace(mapping["plex_path"], mapping["app_path"])
                                remapped = True

                        if not os.path.exists(movie_path):
                            self.callbacks.debug(f"ERROR: Path '{movie_path}' does not exist")
                            result = f"❌ {desc} | Error saving asset: {movie_path} {f'({original_path}) ' if remapped else ''}does not exist"
                            self.callbacks.log(message=result)
                            self.callbacks.record_result(result=result, count_asset=False, library=library)
                            continue

                        saver.dest_dir = movie_path
                    
                    elif self.kometa:
                        asset_folder = get_path_parts(movie_path)[-1]
                        base_dir = (DOCKER_KOMETA_TEMP_PATH if self.options.temp else DOCKER_KOMETA_ASSETS_PATH) if globals.docker else getattr(globals.config, "temp_dir" if self.options.temp else "kometa_base", None)
                        saver.dest_dir = os.path.join(base_dir, library, asset_folder)

                    self.callbacks.debug(f"Destination directory is {saver.dest_dir}")
                    saver.dest_file_name = ARTWORK_FILENAME_MAP.get(artwork.get('file_type'), 'poster')
                    saver.dest_file_ext = ".jpg"
                    saver.set_description(desc)
                    saver.set_options(self.options)
                    if locally_matched:
                        saver.confirm_match = lambda a=artwork, item=movie_item: self._artwork_matches_item(a, item, "movie")
                    result = saver.save_to_kometa()
                    if result.startswith("✅"):
                        artwork["status"] = "new"
                    elif result.startswith("♻️"):
                        artwork["status"] = "updated"                    
                    if self.local_assets and (result.startswith("✅") or result.startswith("♻️")):
                        movie_item.refresh()
                else:
                    uploader = PlexUploader(movie_item, artwork_type, artwork_id)
                    uploader.set_artwork(artwork)
                    uploader.track_artwork_ids = self.config.track_artwork_ids
                    uploader.reset_overlay = self.config.reset_overlay
                    uploader.skip_locked = self.skip_locked
                    uploader.allow_artist_updates = self.allow_artist_updates
                    uploader.artist_assets = self.artist_assets
                    uploader.retry_attempts = self.config.upload_retry_attempts
                    uploader.retry_backoff = self.config.upload_retry_backoff_seconds
                    if locally_matched:
                        uploader.confirm_match = lambda a=artwork, item=movie_item: self._artwork_matches_item(a, item, "movie")
                    uploader.set_description(desc)
                    uploader.set_options(self.options)
                    result = uploader.upload_to_plex()
                self.callbacks.record_result(result=result, artwork=artwork if self.kometa_auto_run else None, count_asset=False, library=library)
                self.callbacks.log(message=result)
            self.callbacks.assets(1)
            self.callbacks.advance_task(1, description)

    def process_tv_artwork(
            self,
            item_key: Tuple[str, Optional[int], Optional[int], Optional[str], str],
            artwork_list: List[TVArtwork]
        ) -> None:
        if not artwork_list:
            return

        title, year, tmdb_id, author, source = item_key
        year = self.options.year or year

        # Since the TPDb scraper doesn't fetch the TMDb ID up front for each poster, we resolve it here
        description = f"{title} ({year}) • {author}" if year else f"{title} • {author}"
        any_poster_id = next(
            (a.get("id") for a in artwork_list if a.get("id") and a.get("id") != "Upload"),
            None
        )
        locally_matched, resolved_tmdb_id = self._resolve_tmdb_id(item_key, any_poster_id, description, MediaType.TV_SHOW)
        tmdb_id = resolved_tmdb_id or tmdb_id
        lookup_key = (title, year, tmdb_id, author, source)

        self.staging: bool = self.kometa and (globals.config.stage_assets or self.options.stage)

        try:
            tv_show_items, libraries = self.plex.find_in_library(MediaType.TV_SHOW, lookup_key)
        except PlexConnectorException as e:
            raise PlexConnectorException(str(e))
        except Exception as e:
            raise Exception from e

        if not tv_show_items:
            if len(artwork_list) == 1:
                single_type = ARTWORK_TYPE_MAP.get(artwork_list[0].get("file_type"))
                raise ShowNotFound(f"{description} | {single_type} not processed (Show not available on Plex)")
            raise ShowNotFound(f"{description} | {len(artwork_list)} asset{_plural(len(artwork_list))} not processed (Show not available on Plex)")

        self.callbacks.debug(f"Found TMDb ID '{tmdb_id}' in {len(libraries)} librar{_plural(len(libraries), ending='ies')}.")

        normalized_mappings = [{
            "plex_path": normalize_path(mapping.get("plex_path", "")),
            "app_path": normalize_path(mapping.get("app_path", "")),
        } for mapping in globals.config.path_mappings] if self.local_assets else []

        # Cache per-library Plex metadata once so we don't re-fetch seasons/episodes/paths on every asset
        library_cache: dict[str, dict] = {}
        for tv_show, library in zip(tv_show_items, libraries):
            show_path = normalize_path(tv_show.locations[0])
            asset_folder = get_path_parts(show_path)[-1]
            cleaned_title = title_cleaner(tv_show.title)
            episodes_by_season: dict[int, dict[int, Any]] = {}
            for ep in tv_show.episodes():
                episodes_by_season.setdefault(ep.seasonNumber, {})[ep.index] = ep
            library_cache[library] = {
                "alt_title": cleaned_title if cleaned_title != title else None,
                "plex_year": getattr(tv_show, "year", None),
                "rating_key": getattr(tv_show, "ratingKey", None),
                "labels": [str(label) for label in tv_show.labels] if hasattr(tv_show, "labels") else [],
                "asset_folder": asset_folder,
                "show_path": show_path,
                "seasons": {s.index: s for s in tv_show.seasons()},
                "episodes": episodes_by_season
            }

        for artwork in artwork_list:
            if globals.cancel_scrape:
                break
            for tv_show, library in zip(tv_show_items, libraries):
                upload_target = None
                file_name = None
                result = None
                cached = library_cache[library]

                season = artwork.get('season')
                if is_numeric(season) and season == 0:
                    season = "Specials"
                elif season:
                    season = f"Season {artwork['season']:02}"

                if artwork['season'] is None and artwork['episode'] is None:
                    raise ShowNotFound(f"{title} ({year}) • {author} | Not available on Plex")
                elif is_numeric(artwork['season']) and is_numeric(artwork['episode']):
                    description = f"{title} ({year}) • {author} • {season} • Episode {artwork['episode']:02}"
                elif (artwork['episode'] is None or artwork['episode'] == "Cover") and is_numeric(artwork['season']):
                    description = f"{title} ({year}) • {author} • {season}"
                elif artwork['season'] is None or artwork['season'] in ["Cover", "Backdrop"] or isinstance(artwork['season'], str) and artwork['season'].startswith("SquareArt"):
                    description = f"{title} ({year}) • {author}"

                artwork_type = ARTWORK_TYPE_MAP.get(artwork.get('file_type'))
                
                artwork["title"] = title
                artwork["year"] = year
                artwork["tmdb_id"] = tmdb_id
                artwork["author"] = author
                artwork["source"] = source
                artwork["library"] = library
                artwork["media_type"] = MediaType.TV_SHOW.value

                alt_title = cached["alt_title"]
                if alt_title:
                    artwork["alt_title"] = alt_title
                else:
                    artwork.pop("alt_title", None)

                if cached["rating_key"] is not None:
                    artwork["overlay"] = KOMETA_OVERLAY_LABEL in cached["labels"]
                    artwork["ratingKey"] = cached["rating_key"]

                # Use the actual TV show title from Plex in case it differs from the artwork title (if it's a foreign title, etc.)
                desc = description.replace(title, alt_title) if alt_title else description
                # Use the year from Plex if it differs
                plex_year = cached["plex_year"]
                desc = desc.replace(f"({year})", f'({plex_year})') if plex_year else desc
                
                asset_folder = cached["asset_folder"]
                show_path = cached["show_path"]
                final_path = show_path
                item_path = show_path

                try:
                    if isinstance(artwork['season'], str):
                        # This is a show-level asset, it could be a show cover, background or square art
                        final_path = show_path
                        if artwork['season'] == "Cover":
                            upload_target = tv_show
                            file_name = "poster"
                        elif artwork['season'] == "Backdrop":
                            upload_target = tv_show
                            file_name = "background"
                        elif "SquareArt" in artwork['season']:
                            sq = artwork['season'].split("_")[-1]
                            upload_target = tv_show
                            if sq == "0":
                                # For the first square art asset processed, we set the upload target (for Plex uploads)
                                # and the file_name to 'square.ext' for Kometa asset directory
                                file_name = "square"
                            elif self.kometa:
                                # If there's more than one square art asset in the set and we're saving to Kometa asset directory,
                                # we save the additional assets as 'square_alt_#.ext' so the user can rename the one they want to use
                                file_name = f"square_alt_{sq}"
                            else:
                                # If we're applying directly to a Plex server, only process the first one and ignore the rest
                                result = f"⚠️ {desc} | Ignoring additional square art asset"
                                self.callbacks.log(message=result)
                                self.callbacks.record_result(result=result, count_asset=False, library=library)
                                continue

                    elif is_numeric(artwork['season']) and artwork['season'] >= 0:
                        # This is either a season asset (season cover) or an episode asset (title card)
                        _season = cached["seasons"].get(artwork["season"])
                        is_season_available = _season is not None
                        if is_season_available:
                            artwork["parent_key"] = cached["rating_key"]
                            artwork["ratingKey"] = getattr(_season, "ratingKey", artwork["parent_key"])
                            _s_labels = [str(label) for label in _season.labels] if hasattr(_season, "labels") else []
                            artwork["overlay"] = KOMETA_OVERLAY_LABEL in _s_labels
                        else:
                            artwork.pop("ratingKey", None)

                        if self.local_assets and is_season_available:
                            item_path = normalize_path(_season.episodes()[0].media[0].parts[0].file)
                            final_path = os.path.dirname(item_path)

                        if artwork['episode'] == "Cover" or artwork['episode'] is None:
                            # This is a season cover
                            if is_season_available or (self.staging and season != "Specials"):
                                self.callbacks.debug(f"Staging is {'enabled' if self.staging else 'disabled'}")
                                file_name = f"Season{artwork['season']:02}"

                                if artwork['season'] == 0 and self.local_assets:
                                    file_name = "season-specials-poster"

                                if not self.kometa:
                                    upload_target = _season
                            else:
                                artwork["unavailable"] = True
                                result = f"⚠️ {desc} | {season} not available in {library}"
                                self.callbacks.log(message=result)
                                self.callbacks.record_result(result=result, count_asset=False, library=library)
                                continue

                        elif is_numeric(artwork['episode']) and artwork['episode'] >= 0:
                            # This is a title card
                            if is_season_available or (self.staging and season != "Specials"):
                                if is_season_available:
                                    _episode = cached["episodes"][artwork["season"]].get(artwork["episode"])
                                    is_episode_available = _episode is not None
                                else:
                                    _episode = None
                                    is_episode_available = False

                                if is_episode_available:
                                    artwork["parent_key"] = cached["rating_key"]
                                    artwork["ratingKey"] = getattr(_episode, "ratingKey", artwork["parent_key"])
                                    _e_labels = [str(label) for label in _episode.labels] if hasattr(_episode, "labels") else []
                                    artwork["overlay"] = KOMETA_OVERLAY_LABEL in _e_labels
                                else:
                                    artwork.pop("ratingKey", None)

                                if (is_season_available and is_episode_available) or self.staging:
                                    file_name = f"S{artwork['season']:02}E{artwork['episode']:02}"
                                    if self.local_assets and is_episode_available:
                                        # To save as local asset the filename has to match the episode filename
                                        ep_path = _episode.media[0].parts[0].file
                                        file_name = os.path.splitext(get_path_parts(ep_path)[-1])[0]
                                    if not self.kometa:
                                        upload_target = _episode
                                else:
                                    artwork["unavailable"] = True
                                    result = f"⚠️ {desc} | {season}, Episode {artwork['episode']:02} not available in {library}"
                                    self.callbacks.log(message=result)
                                    self.callbacks.record_result(result=result, count_asset=False, library=library)
                                    continue
                            else:
                                artwork["unavailable"] = True
                                result = f"⚠️ {desc} | {season} not available in {library}"
                                self.callbacks.log(message=result)
                                self.callbacks.record_result(result=result, count_asset=False, library=library)
                                continue

                except (AttributeError, KeyError, NotFound) as e:
                    raise ShowNotFound(f"{desc} | Not available on Plex in {library}: {e.name}") from e
                    
                if self.local_assets or self.kometa:
                    saver = KometaSaver(artwork_type, library)
                    saver.download_timeout = self.config.kometa_download_timeout
                    saver.retry_attempts = self.config.upload_retry_attempts
                    saver.retry_backoff = self.config.upload_retry_backoff_seconds
                    saver.set_artwork(artwork)

                    if self.local_assets and upload_target:
                        remapped = False
                        for mapping in normalized_mappings:
                            if mapping["plex_path"] in final_path:
                                self.callbacks.debug(f"Replacing {mapping["plex_path"]} for {mapping["app_path"]}")
                                final_path = final_path.replace(mapping["plex_path"], mapping["app_path"])
                                remapped = True

                        if not os.path.exists(final_path):
                            self.callbacks.debug(f"ERROR: Path '{final_path}' does not exist")
                            result = f"❌ {desc} | Error saving asset: {final_path} {f'({os.path.dirname(item_path)}) ' if remapped else ''}does not exist"
                            self.callbacks.log(message=result)
                            self.callbacks.record_result(result=result, count_asset=False, library=library)
                            continue

                        saver.dest_dir = final_path

                    elif self.kometa:
                        base_dir = (DOCKER_KOMETA_TEMP_PATH if self.options.temp else DOCKER_KOMETA_ASSETS_PATH) if globals.docker else getattr(globals.config, 'temp_dir' if self.options.temp else 'kometa_base', None)
                        saver.dest_dir = os.path.join(base_dir, library, asset_folder)

                    self.callbacks.debug(f"Destination directory is {saver.dest_dir}")
                    saver.dest_file_name = file_name
                    saver.dest_file_ext = ".jpg"
                    saver.set_description(desc)
                    saver.set_options(self.options)

                    if locally_matched:
                        saver.confirm_match = lambda a=artwork, item=tv_show: self._artwork_matches_item(a, item, "tv")
                    
                    result = saver.save_to_kometa()
                    if result.startswith("✅"):
                        artwork["status"] = "new"
                    elif result.startswith("♻️"):
                        artwork["status"] = "updated"                                             

                    if self.local_assets and upload_target and (result.startswith("✅") or result.startswith("♻️")):
                        upload_target.refresh()

                elif upload_target:
                    artwork_id = ARTWORK_ID_MAP.get(artwork.get('file_type'))
                    uploader = PlexUploader(upload_target, artwork_type, artwork_id)
                    uploader.set_artwork(artwork)
                    uploader.track_artwork_ids = self.config.track_artwork_ids
                    uploader.reset_overlay = self.config.reset_overlay
                    uploader.skip_locked = self.skip_locked
                    uploader.allow_artist_updates = self.allow_artist_updates
                    uploader.artist_assets = self.artist_assets
                    uploader.retry_attempts = self.config.upload_retry_attempts
                    uploader.retry_backoff = self.config.upload_retry_backoff_seconds
                    if locally_matched:
                        uploader.confirm_match = lambda a=artwork, item=tv_show: self._artwork_matches_item(a, item, "tv")
                    uploader.set_description(desc)
                    uploader.set_options(self.options)
                    result = uploader.upload_to_plex()

                self.callbacks.log(message=result)
                self.callbacks.record_result(result=result, artwork=artwork if self.kometa_auto_run else None, count_asset=False, library=library)
            self.callbacks.assets(1)
            self.callbacks.advance_task(1, description)
