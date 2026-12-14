"""
Service for coordinating artwork scraping and uploading.

This service handles the business logic of scraping artwork and processing
it for upload to Plex, separating it from UI/notification concerns.
"""

import os, time
from typing import Optional, Callable, Tuple, List, Dict
from scrapers.scraper import Scraper
from processors.upload_processor import UploadProcessor
from plex.plex_connector import PlexConnector
from models.options import Options
from models.callbacks import ProcessingCallbacks
from utils.utils import elapsed_time, _plural
from core import globals
from core.exceptions import (
    PlexConnectorException,
    ScraperException,
    CollectionNotFound,
    CollectionsNotSupported,
    MovieNotFound,
    ShowNotFound
)

class ArtworkProcessor:
    """Coordinates scraping and uploading of artwork."""

    def __init__(self, plex: PlexConnector, callbacks: Optional[ProcessingCallbacks]) -> None:
        self.plex = plex
        self.callbacks = callbacks

    def scrape_and_process(
        self,
        url: str,
        options: Options
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Scrape artwork from a URL and process it for upload to Plex.

        Args:
            url: URL to scrape
            options: Processing options
            callbacks: Optional callbacks for UI updates

        Returns:
            Title of the scraped content, or None if no title found

        Raises:
            PlexConnectorException: If Plex connection fails
            ScraperException: If scraping fails
        """

        # Check Plex connection
        try:
            self.plex.connect()
        except PlexConnectorException as e:
            self.callbacks.log(f"❌ Plex connection error: {str(e)}")
            raise PlexConnectorException(f"Plex connection error: {str(e)}") from e

        # Scrape the artwork
        scraper = Scraper(url=url, callbacks=self.callbacks)
        scraper.set_options(options)

        try:
            start_time = time.time()
            self.callbacks.debug("Calling scraper.scrape")
            scraper.scrape()
            self.callbacks.debug("Returned from scraper.scrape")
        except ScraperException as e:
            self.callbacks.log(f"❌ Scraper error: {str(e)}")
            raise ScraperException(f"Scraper error: {str(e)}") from e

        # Process the scraped artwork
        self.callbacks.total_assets = scraper.total - scraper.skipped
        processor = UploadProcessor(self.plex, self.callbacks)
        processor.set_options(options)
        # allow_artist_updates needs to know which posters belong to the artist being processed.
        # The cached scrape builds that from the index (tombstones included); otherwise derive it
        # from what this scrape collected.
        processor.artist_assets = scraper.artist_assets if getattr(scraper, "artist_assets", None) is not None \
            else self._artist_assets_from_scrape(scraper)

        description = f"TBDb portfolio • {scraper.author}" if "/user" in url else f"{scraper.title} • {scraper.author}"

        self.callbacks.progress(0, 0, description, "main")

        self.callbacks.log(f"🔍 {description} | Fetched {scraper.total} asset{_plural(scraper.total)} from {f"ThePosterDB" if scraper.source == "theposterdb" else "MediUX"}")
        if scraper.errored > 0:
            self.callbacks.log(f"⚠️ {description} | Encountered errors scraping {scraper.errored} asset{_plural(scraper.errored)} from {f"ThePosterDB" if scraper.source == "theposterdb" else "MediUX"}")
        if scraper.skipped > 0:
            self.callbacks.log(f"⏩ {description} | Skipping {scraper.skipped} asset{_plural(scraper.skipped)} based on exclusions ({scraper.exclusions}), filters ({scraper.filtered}) or errors ({scraper.errored}). Processing {scraper.total - scraper.skipped} asset{_plural(scraper.total - scraper.skipped)}.")

        if scraper.total - scraper.skipped == 0:
            self.callbacks.progress(1, 1, f"{description} • All assets skipped", "main")

        # Start progress tracking for this URL's non-skipped assets
        self.callbacks.start_task(scraper.total - scraper.skipped, description)

        title = f"for {scraper.title}" if scraper.title else ""
        is_bulk = bool(self.callbacks.bulk_total)
        
        # Process collections
        for col_key, artwork_list in scraper.collection_artwork.items():
            self.callbacks.debug(f"Processing collection key: {col_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=col_key,
                artwork_list=artwork_list,
                process_func=processor.process_collection_artwork
            )            

        # Process movies
        for movie_key, artwork_list in scraper.movie_artwork.items():
            self.callbacks.debug(f"Processing movie key: {movie_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=movie_key,
                artwork_list=artwork_list,
                process_func=processor.process_movie_artwork
            )

        # Process TV shows
        for show_key, artwork_list in scraper.tv_artwork.items():
            self.callbacks.debug(f"Processing TV show key: {show_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=show_key,
                artwork_list=artwork_list,
                process_func=processor.process_tv_artwork
            )

        end_time = time.time()
        elapsed = elapsed_time(end_time - start_time)
        lib_count = len(self.callbacks.url_libraries_touched)
        lib_note = f" across {lib_count} libraries [{', '.join(self.callbacks.url_libraries_touched)}]" if lib_count > 1 else f" in {self.callbacks.url_libraries_touched.pop()}" if lib_count == 1 else ""
        if globals.cancel_scrape:
            self.callbacks.progress(1, 1, "", "main")  # nudge to 100% so the frontend clears the bar (it only hides at 100%)
            self.callbacks.log(f"🛑 {description} | Canceled by user • {self.callbacks.url_success_count} asset{_plural(self.callbacks.url_success_count)} updated{lib_note} before stopping")
            if not is_bulk:
                self.callbacks.status(f"Process canceled {f'{title} by {scraper.author}' if title else f"for {scraper.author}'s TPDb portfolio"}", "warning")
        else:
            failed_note = f" • {self.callbacks.url_failed_count} asset{_plural(self.callbacks.url_failed_count)} failed" if self.callbacks.failed_counter and self.callbacks.url_failed_count else ""
            self.callbacks.log(f"✔️ {description} | {scraper.total - scraper.skipped} asset{_plural(scraper.total - scraper.skipped)} processed in {elapsed} • {self.callbacks.url_success_count} asset{_plural(self.callbacks.url_success_count)} updated{lib_note}{failed_note}")
            if not is_bulk:
                self.callbacks.status(f"Process completed {f'{title} by {scraper.author}' if title else f"for {scraper.author}'s TPDb portfolio"}", "success")
        return scraper.title, scraper.author

    @staticmethod
    def _artist_assets_from_scrape(scraper) -> dict:
        """Fallback ownership map when there's no cached index: md5(url) -> asset id for every
           poster this scrape collected. Enough to recognise artwork we applied from the same
           run's artist; an asset the artist has since removed just falls back to protected."""
        from utils.utils import calculate_md5
        mapping = {}
        all_scraped_artwork_items = []
        for items in scraper.movie_artwork.values():
            all_scraped_artwork_items.extend(items)
        for items in scraper.tv_artwork.values():
            all_scraped_artwork_items.extend(items)
        for items in scraper.collection_artwork.values():
            all_scraped_artwork_items.extend(items)

        for artwork in all_scraped_artwork_items:
            url = artwork.get("url")
            asset_id = artwork.get("id")
            if url and str(asset_id).isdigit():
                mapping[calculate_md5(url.split("&_cb=")[0])] = int(asset_id)
        return mapping

    def _process_single_item(
        self,
        item_key: Tuple,
        artwork_list: List[Dict],
        process_func: Callable[[Tuple, List[Dict]], None]
    ) -> None:
        count = len(artwork_list)
        title = item_key[0]
        year = item_key[1] if len(item_key) == 5 else None
        author = item_key[-2]
        desc = f"{title} ({year}) • {author}" if year else f"{title} • {author}"

        """
        Process a single piece of artwork with error handling.

        Args:
            item_key: The key for the movie/TV show/collection
            artwork_list: List of Artwork dictionaries for the key
            process_func: Function to process the artwork (from UploadProcessor)
        """
        try:
            # Process the artwork
            process_func(item_key, artwork_list)

        except CollectionNotFound as e:
            result = f"⚠️ {str(e)}"
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except CollectionsNotSupported as e:
            result = f"⏩ {str(e)}"
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except MovieNotFound as e:
            result = f"⚠️ {str(e)}"
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except ShowNotFound as e:
            result = f"⚠️ {str(e)}"
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except ScraperException as e:
            result = f"❌ {str(e)}"
            self.callbacks.debug(f"ScraperException: {str(e)}")
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except PlexConnectorException as e:
            result = f"❌ {str(e)}"
            self.callbacks.debug(f"PlexConnectorException: {str(e)}")
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)

        except Exception as e:
            result = f"❌ {str(e)}"
            title = item_key[0]
            year = item_key[1] if len(item_key) == 5 else None
            self.callbacks.log(result)
            self.callbacks.record_result(result, count=count)
            self.callbacks.advance_task(count, desc)
            self.callbacks.debug(f"Error processing {title} {f'({year})' if year else ''}: {str(e)}")
            self.callbacks.status(
                f"Error: {str(e)}",
                "danger",
                False,  # no spinner
                False   # not sticky
            )

    def process_uploaded_files(
        self,
        artwork_dict: dict,
        skipped: int,
        zip_title: Optional[str],
        zip_author: Optional[str],
        zip_source: Optional[str],
        options: Options,
        override_title: Optional[str] = None
    ) -> None:
        """
        Process a list of uploaded artwork files.

        Args:
            file_list: List of artwork dictionaries with 'media', 'title', etc.
            options: Processing options
            callbacks: Optional callbacks for UI updates
            override_title: Optional title to override in all files
        """
        processor = UploadProcessor(self.plex, self.callbacks)
        processor.set_options(options)

        total_files = sum(len(assets) for category in artwork_dict.values() for assets in category.values())
        title = override_title if override_title else zip_title if zip_title else "Unknown"
        year = options.year if options.year else None
        author = zip_author if zip_author else "Unknown"
        source = zip_source if zip_source else "Unknown"
        description = f"{title}{f' ({year})' if year else ''} • {author}"

        if total_files > 0:
            # ZIP file titles don't contain year info, even for ZIPs of single movies or TV shows
            # In that case, we try to infer the year from the first file's metadata
            # We determine if it's a single movie/TV ZIP by checking if the title of the ZIP file is part of the title of the first file
            # Otherwise we assume it's a ZIP file containing artwork for multiple shows/movies/collections and leave year as None
            year = next((key[1] for category in artwork_dict.values() for key in category if key[1] and len(key) == 5), None)
            self.callbacks.debug(f"Processing {total_files} file{_plural(total_files)} from {source} ZIP file for {description}")
        else:
            year = None
            self.callbacks.debug("No files to process in uploaded ZIP file")
        
        # Initial progress update
        self.callbacks.debug("Processing uploaded file...")
        # self.callbacks.progress(0, total_files, "Processing ZIP file")
        
        # Start progress tracking for this ZIP file's non-skipped assets
        self.callbacks.start_task(total_files, f"{description} • Processing ZIP file")

        self.callbacks.log(f"⚙️ {description} | Obtained {total_files + skipped} asset{_plural(total_files + skipped)} from uploaded {'MediUX' if source=="mediux" else 'TPDb'} ZIP file")
        if skipped > 0:
            self.callbacks.log(f"⏩ {description} | Skipping {skipped} asset{_plural(skipped)} based on filters | Processing {total_files} asset{_plural(total_files)}")

        # Process collections
        for col_key, artwork_list in artwork_dict["collections"].items():
            self.callbacks.debug(f"Processing collection key: {col_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=col_key,
                artwork_list=artwork_list,
                process_func=processor.process_collection_artwork
            )               
        # Process TV shows
        for show_key, artwork_list in artwork_dict["tv_shows"].items():
            self.callbacks.debug(f"Processing TV show key: {show_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=show_key,
                artwork_list=artwork_list,
                process_func=processor.process_tv_artwork
            )
        # Process movies
        for movie_key, artwork_list in artwork_dict["movies"].items():
            self.callbacks.debug(f"Processing movie key: {movie_key}")
            if globals.cancel_scrape:
                break
            self._process_single_item(
                item_key=movie_key,
                artwork_list=artwork_list,
                process_func=processor.process_movie_artwork
            )
        # Process unidentified/unavaiable media
        for key, artwork_list in artwork_dict["unavailable"].items():
            self.callbacks.debug(f"Processing unavailable key: {key}")
            desc = f"{key[0]}{f' ({key[1]})' if len(key) == 5 and key[1] else ''} • {key[-2]}"
            if globals.cancel_scrape:
                break
            self.callbacks.advance_task(len(artwork_list))
            self.callbacks.log(f"⚠️ {desc} | Skipped {len(artwork_list)} asset{_plural(len(artwork_list))} | Movie or TV Show not available on Plex")

        for artwork in (a for category in artwork_dict.values() for assets in category.values() for a in assets):
            try:
                os.remove(artwork['path'])  # Remove the temporary file after processing
                self.callbacks.debug(f"Deleted temporary file: {artwork['path']}")
            except OSError as e:
                self.callbacks.debug(f"Failed to delete temporary file: {artwork['path']} - {str(e)}")
                pass
            try:
                os.rmdir(os.path.dirname(artwork['path']))  # Remove the temporary directory if empty
                self.callbacks.debug(f"Deleted temporary directory: {os.path.dirname(artwork['path'])}")
            except OSError:
                pass

        # Final progress update
        failed_note = f" • {self.callbacks.failed_counter[0]} asset{_plural(self.callbacks.failed_counter[0])} failed" if self.callbacks.failed_counter[0] > 0 else ""
        lib_num = len(self.callbacks.libraries_touched)
        lib_note = f" across {lib_num} libraries [{', '.join(self.callbacks.libraries_touched)}]" if lib_num > 1 else f" in {self.callbacks.libraries_touched.pop()}" if lib_num == 1 else ''

        if globals.cancel_scrape:
            self.callbacks.progress(1, 1, "", "main")
            self.callbacks.log(f"🛑 {description} | Stopped by user: {self.callbacks.assets_processed[0]} file{_plural(self.callbacks.assets_processed[0])} processed • {self.callbacks.success_counter[0]} asset{_plural(self.callbacks.success_counter[0])} updated{failed_note}{lib_note}")

        else:
            self.callbacks.progress(1, 1, f"Processing ZIP file • {total_files} of {total_files}")
            self.callbacks.log(f"✔️ {description} | {total_files} file{_plural(total_files)} processed • {self.callbacks.success_counter[0]} asset{_plural(self.callbacks.success_counter[0])} updated{failed_note}{lib_note}")
