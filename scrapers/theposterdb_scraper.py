import math, time
from typing import Optional, Any
from processors import media_metadata
from utils import soup_utils
from utils.utils import calculate_md5, _plural
from models.options import Options
from models.callbacks import ProcessingCallbacks
from core.exceptions import ScraperException
from core.config import Config
from core import globals
from core.enums import MediaType, ScraperSource, FileType
from core.constants import TPDB_API_ASSETS_URL, TPDB_USER_UPLOADS_PER_PAGE, RECONCILE_MIN_COVERAGE, TPDB_COLLECTION_MEDIA_TYPES
from models.artwork_types import MovieArtworkDict, TVArtworkDict, CollectionArtworkDict

import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlparse
from services.asset_index import AssetIndex, page_is_fully_known, full_crawl_due


class ThePosterDBScraper:

    def __init__(self, url: str, callbacks: Optional[ProcessingCallbacks]) -> None:
        self.soup: Optional[Any] = None
        self.url: str = url
        self.title: Optional[str] = None
        self.options: Options = Options()
        self.config: Config = Config()
        self.callbacks: Optional[ProcessingCallbacks] = callbacks
        self.config.load()
        self.author: Optional[str] = None
        self.tmdb_id: Optional[int] = None
        self.skipped: int = 0
        self.exclusions: int = 0
        self.filtered: int = 0
        self.errored: int = 0
        self.total: int = 0
        self.is_child: bool = False

        self.movie_artwork: MovieArtworkDict = {}
        self.tv_artwork: TVArtworkDict = {}
        self.collection_artwork: CollectionArtworkDict = {}

        self.user_uploads: int = 0
        self.user_pages: int = 0
        self.artist_assets: Optional[dict] = None  # {md5(asset url): asset id} from the cached index, for allow_artist_updates

        # When set to a list, get_posters records every parsed asset (pre-filter) into it so a
        # user crawl can populate the persistent index. None (default) disables recording.
        self.catalog: Optional[list] = None


    # Set options - otherwise will use defaults of False
    def set_options(self, options: Options) -> None:
        self.options = options


    # Scrape The Poster DB
    def scrape(self) -> None:

        """
        If we were passed a poster link, it should have a link to its corresponding poster set.
        Even if it's just one poster, it still belongs to a poster set. So, let's find that link and retrieve its contents.
        Then, we will grab the main set of posters from the poster set URL, as well as any additional sets or posters required.

        Returns:
            bool: True if the posters were successfully grabbed, False otherwise.
        """
        try:

            if "/user/" in self.url and not self.is_child:
                self.soup = soup_utils.cook_soup(self.url)
                self.callbacks.debug(f"★ Got a valid user URL {self.url}")
                self.callbacks.debug(f"★ Processing user URL with options {self.options}")

                # Get the user information, don't bother with set title because it's a user page
                self.get_set_author(self.soup)

                # Find out how many total assets and pages there are for this user
                self.scrape_user_info()
                self.callbacks.log(f"🔄 TPDb portfolio • {self.author} | Processing {self.user_pages} asset page{_plural(self.user_pages)} with {self.user_uploads} asset{_plural(self.user_uploads)}")
                self.callbacks.debug(f"There are {self.user_uploads} asset{_plural(self.user_uploads)} and {self.user_pages} page{_plural(self.user_pages)} for user {self.author}")
                self.callbacks.progress(0, 0, f"Collecting assets from TPDb user {self.author}")

                # With the persistent index enabled, only fetch pages until we reach uploads we
                # have already seen, then apply the user's full catalogue from the index.
                if self.config.cache_user_scrapes:
                    try:
                        self._scrape_user_cached()
                        return
                    except sqlite3.Error as cache_error:
                        self.callbacks.debug(f"Asset index unavailable ({cache_error}); crawling every page", "ThePosterDBScraper/scrape")
                        self._reset_user_collections()

                collected = 0
                for user_page in range(self.user_pages):
                    if globals.cancel_scrape:
                        break
                    self.callbacks.progress(user_page + 1, self.user_pages, f"Collecting assets from TPDb user {self.author} • {user_page + 1} of {self.user_pages} page{_plural(self.user_pages)} • {collected} asset{_plural(collected)} collected of {self.user_uploads}")
                    assets_before = self.total
                    page_scraped = self.scrape_user_page(user_page)
                    movies = sum(len(self.movie_artwork[key]) for key in self.movie_artwork)
                    collections = sum(len(self.collection_artwork[key]) for key in self.collection_artwork)
                    shows = sum(len(self.tv_artwork[key]) for key in self.tv_artwork)
                    collected = movies + shows + collections
                    self.callbacks.debug(f"Processed {user_page + 1} out of {self.user_pages} user pages. Collected {movies} movie, {collections} collection and {shows} TV show assets so far, skipped {self.skipped}")

                    # The uploads counter can be higher than the number of assets actually listed,
                    # so the page count derived from it can overshoot. A page that scraped cleanly
                    # but held nothing is the end of the user's uploads. A page that failed also
                    # adds nothing, so only stop when the page itself was fine.
                    if page_scraped and self.total == assets_before:
                        self.callbacks.debug(f"No assets on page {user_page + 1}, the user's uploads end here")
                        break
                self.callbacks.debug(f"Total assets collected: {collected} of {self.user_uploads}")

                return

            if "/poster/" in self.url:
                self.callbacks.debug(f"★ Got a poster URL {self.url}, looking up the correct set URL...")
                poster_soup = soup_utils.cook_soup(self.url)
                # Fetch TMDb ID from poster page since we're already here
                try:
                    self.tmdb_id = int(poster_soup.find('div', {"data-media-id": True})['data-media-id'])
                    self.callbacks.debug(f"★ Obtained TMDb ID {self.tmdb_id} from poster page")
                except (KeyError, TypeError, ValueError) as e:
                    self.callbacks.debug(f"Unable to obtain TMDb ID from poster page: {str(e)}")

                self.url = poster_soup.find('a', title='View Set Page')['href']

            if self.url and ("/set/" in self.url or "/user/" in self.url):
                self.soup = soup_utils.cook_soup(self.url)
                if not self.is_child:
                    self.callbacks.debug(f"★ Got a valid URL {self.url}")
                    self.callbacks.debug(f"★ Processing URL with options {self.options}")

                if "/user/" not in self.url: # Only get the title if it's not a user URL
                    self.get_set_title(self.soup)
                self.get_set_author(self.soup)

                # Get the standard set of posters on the TPDb page
                self.scrape_posters(self.soup)

                # Get the additional posters if required
                if self.options.add_posters:
                    self.scrape_additional_posters()

                # Get the additional sets if required
                if self.options.add_sets:
                    self.scrape_additional_sets()

                self.skipped = self.exclusions + self.filtered + self.errored

                num_assets = (
                    sum(len(v) for v in self.collection_artwork.values())
                    + sum(len(v) for v in self.movie_artwork.values())
                    + sum(len(v) for v in self.tv_artwork.values())
                )
                self.total = num_assets + self.skipped

                if self.errored > 0:
                    self.callbacks.debug(f"⚠️ Encountered errors scraping {self.errored} artwork item{_plural(self.errored)} from {self.url}")
                if self.skipped > 0:
                    self.callbacks.debug(f"⏩ Skipped {self.skipped} assets{_plural(self.skipped)} out of {self.total} based on exclusions ({self.exclusions}), filters ({self.filtered}) or errors ({self.errored}).")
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

                return

            else:
                raise ScraperException(f"Invalid or unsupported URL for ThePosterDB: {self.url}")
        except ScraperException:
            raise
        except Exception as e:
            self.callbacks.debug(f"Error processing URL {self.url} from ThePosterDB: {str(e)}")
            raise ScraperException(f"Could not process URL for ThePosterDB: {self.url}") from e

    def scrape_user_info(self) -> None:
        try:
            self.soup = soup_utils.cook_soup(self.url)
            span_tag = self.soup.find('span', class_='numCount')
            number_str = span_tag['data-count']
            self.user_uploads = int(number_str)
            self.user_pages = math.ceil(self.user_uploads / TPDB_USER_UPLOADS_PER_PAGE)
        except (AttributeError, KeyError, ValueError, TypeError) as e:
            raise ScraperException(f"Can't get user information, please check the URL you're using") from e

    def scrape_user_page(self, page, catalog=None) -> bool:
        
        try:
            page_url = f"{self.url}?section=uploads&page={page + 1}"
            child_scraper = ThePosterDBScraper(page_url, self.callbacks)
            child_scraper.set_options(self.options)
            child_scraper.is_child = True
            if catalog is not None:
                child_scraper.catalog = catalog
            child_scraper.scrape()

            for key, items in child_scraper.collection_artwork.items():
                self.collection_artwork.setdefault(key, []).extend(items)
            for key, items in child_scraper.movie_artwork.items():
                self.movie_artwork.setdefault(key, []).extend(items)
            for key, items in child_scraper.tv_artwork.items():
                self.tv_artwork.setdefault(key, []).extend(items)

            self.skipped += child_scraper.skipped
            self.exclusions += child_scraper.exclusions
            self.filtered += child_scraper.filtered
            self.errored += child_scraper.errored
            self.total += child_scraper.total
            return True

        except Exception as e:
            self.callbacks.debug(f"Failed to scrape user asset page {page}: {str(e)}")
            return False

    def get_set_title(self, soup: Any) -> None:
        try:
            self.title = soup.find('p', id = "set-title").a.string
        except (AttributeError, TypeError) as e:
            self.callbacks.debug(f"Set title lookup failed!")
        if self.title:
            self.callbacks.debug(f"Found set title: {self.title}")

    def get_set_author(self, soup: Any) -> None:
        """ 
        Finds the set author by inspecting the HTML source of a set or user page
        """
        if "/set/" in self.url:
            try:
                #self.author = soup.select_one('p#set-title span.font-italic a').string.strip()
                self.author = soup.find('p', class_='uploaded-by text-white d-inline-block text-truncate w-100').a.string
                self.callbacks.debug(f"Found set author: {self.author}")
            except:
                self.callbacks.debug(f"Set author lookup failed {soup}")
        elif "/user/" in self.url:
            try:
                self.author = soup.find('p', class_='h1 mb-0 mr-md-1').a.string
                self.callbacks.debug(f"Found author: {self.author}")
            except:
                self.callbacks.debug(f"Author lookup failed {soup}")

    def get_posters(self, poster_div: Any) -> None:

        """
        Processes the given HTML section to extract poster information.

        Args:
            poster_div (bs4.element.Tag): The HTML element containing the posters.

        Returns:
            None
        """
        cache_buster = f"&_cb={int(time.time())}"

        # The uploads counter can be higher than the number of assets actually listed, so a user
        # crawl can request a page past the last one. Such a page has no poster grid - treat it as
        # empty rather than an error.
        posters = poster_div.find_all('div', class_='col-6 col-lg-2 p-1') if poster_div else []

        if not posters:
            return

        if posters[-1].find('a', class_='rounded view_all'):
            posters.pop()

        for i, poster in enumerate(posters):

            media_type = poster.find('a', class_="text-white", attrs={'data-toggle': 'tooltip', 'data-placement': 'top'}).get('title')
            poster_id = poster.find('div', class_='overlay').get('data-poster-id')

            poster_url = f"{TPDB_API_ASSETS_URL}/{poster_id}{cache_buster}"
            title_p = poster.find('p', class_='p-0 mb-1 text-break').string

            if media_type == MediaType.SHOW.value:
                title, season, year = media_metadata.parse_show(title_p)
                show_key = (title, year, self.tmdb_id, self.author, ScraperSource.THEPOSTERDB.value)

                if season == "Cover":
                    file_type = FileType.SHOW_COVER.value
                else:
                    file_type = FileType.SEASON_COVER.value

                if self.catalog is not None:
                    self.catalog.append({
                        "id": poster_id,
                        "title": title,
                        "year": year,
                        "season": season if isinstance(season, int) else None,
                        "media_type": file_type,
                        "author": self.author,
                        "url": f"{TPDB_API_ASSETS_URL}/{poster_id}"
                    })
                    
                if (self.options.has_no_filters() and file_type in self.config.tpdb_filters) or self.options.has_filter(file_type):
                    if not self.options.is_excluded(poster_id, season if isinstance(season, int) else None, None):
                        self.callbacks.debug(
                            f"{i+1}. ✅ Including {file_type.replace('_', ' ')} for '{title} ({year})'"
                            + (f", Season {season}." if isinstance(season, int) else ".")
                        )
                        self.tv_artwork.setdefault(show_key, []).append({
                            "url": poster_url,
                            "season": season,
                            "episode": None,
                            "id":poster_id,
                            "file_type": file_type
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(
                            f"{i+1}. ⏩ Skipping {file_type.replace('_', ' ')} for '{title} ({year})'"
                            + (f", Season {season}." if isinstance(season, int) else "")
                            + f" based on exclusions."
                        )
                else:
                    self.filtered += 1
                    self.callbacks.debug(
                        f"{i+1}. ⏩ Skipping {file_type.replace('_', ' ')} for '{title} ({year})'"
                        + (f", Season {season}." if isinstance(season, int) else "")
                        + f" based on filters."
                    )
            elif media_type == MediaType.MOVIE.value:
                title, year = media_metadata.parse_movie(title_p)
                movie_key = (title, year, self.tmdb_id, self.author, ScraperSource.THEPOSTERDB.value)

                if self.catalog is not None:
                    self.catalog.append({
                        "id": poster_id,
                        "title": title,
                        "year": year,
                        "season": None,
                        "media_type": "movie_poster",
                        "author": self.author,
                        "url": f"{TPDB_API_ASSETS_URL}/{poster_id}"
                    })
                if (self.options.has_no_filters() and "movie_poster" in self.config.tpdb_filters) or self.options.has_filter("movie_poster"):
                    if not self.options.is_excluded(poster_id):
                        self.callbacks.debug(f"{i+1}. ✅ Including movie poster for '{title} ({year})'.")
                        self.movie_artwork.setdefault(movie_key, []).append({
                            "url": poster_url,
                            "id":poster_id,
                            "file_type": FileType.MOVIE_POSTER.value
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(f"{i+1}. ⏩ Skipping movie poster for '{title} ({year})' based on exclusions.")
                else:
                    self.filtered += 1
                    self.callbacks.debug(f"{i+1}. ⏩ Skipping movie poster for '{title} ({year})' based on filters.")

            elif media_type in TPDB_COLLECTION_MEDIA_TYPES:
                col_key = (title_p, self.author, ScraperSource.THEPOSTERDB.value)
                if self.catalog is not None:
                    self.catalog.append({
                        "id": poster_id,
                        "title": title_p,
                        "year": None,
                        "season": None,
                        "media_type": "collection_poster",
                        "author": self.author,
                        "url": f"{TPDB_API_ASSETS_URL}/{poster_id}"
                    })
                if (self.options.has_no_filters() and "collection_poster" in self.config.tpdb_filters) or self.options.has_filter("collection_poster"):
                    if not self.options.is_excluded(poster_id):
                        self.callbacks.debug(f"{i+1}. ✅ Including collection poster for '{title_p}'.")
                        self.collection_artwork.setdefault(col_key, []).append({
                            "url": poster_url,
                            "id":poster_id,
                            "file_type": FileType.COLLECTION_POSTER.value
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(f"{i+1}. ⏩ Skipping collection poster for '{title_p}' based on exclusions.")
                else:
                    self.filtered += 1
                    self.callbacks.debug(f"{i+1}. ⏩ Skipping collection poster for '{title_p}' based on filters.")
            else:
                if self.catalog is not None:
                    self.catalog.append({
                        "id": poster_id,
                        "title": title_p,
                        "year": None,
                        "season": None,
                        "media_type": "unknown",
                        "author": self.author,
                        "url": f"{TPDB_API_ASSETS_URL}/{poster_id}"
                    })
                self.errored += 1
                self.callbacks.debug(f"⏩ Skipping artwork item - unknown media type: {title_p} | {poster_url}")
                self.callbacks.log(f"{f'⚠️ {self.title} • ' if self.title is not None else '⚠️ TPDb portfolio • '}{self.author} | {title_p} • Skipping asset (unknown media type)")

    def scrape_additional_posters(self) -> None:
        self.callbacks.debug("Looking for additional posters...")
        poster_div = self.soup.find_all('div', class_='row d-flex flex-wrap m-0 w-100 mx-n1 mt-n1')[-1]
        mt4s = self.soup.find('main').find_all('div', class_='mt-4')

        if mt4s:
            additional_posters = mt4s[-1].find('p').find('span').getText()
            if additional_posters == "Additional Posters":
                self.get_posters(poster_div)


    def scrape_additional_sets(self) -> None:
        self.callbacks.debug("Looking for additional sets...")
        mt4s = self.soup.find('main').find_all('div', class_='mt-4')

        for mt4 in mt4s:
            additional_set = mt4.find('p').find('span').getText()
            if additional_set.startswith("Additional Set -"):
                self.callbacks.debug(f"+ {additional_set}")
                poster_div = mt4.find_all('div', class_='row d-flex flex-wrap m-0 w-100 mx-n1 mt-n1')[-1]
                set_url = poster_div.find('a', class_='rounded view_all')['href']
                if set_url:
                    some_more_soup = soup_utils.cook_soup(set_url)
                    self.scrape_posters(some_more_soup)



    def scrape_posters(self, soup: Any) -> None:
        poster_div = soup.find('div', class_='row d-flex flex-wrap m-0 w-100 mx-n1 mt-n1')
        return self.get_posters(poster_div)

    def _reset_user_collections(self) -> None:
        """Clear the collected artwork lists and skip counters for a user scrape."""
        self.movie_artwork = {}
        self.tv_artwork = {}
        self.collection_artwork = {}
        self.skipped = 0
        self.exclusions = 0
        self.filtered = 0
        self.errored = 0
        self.total = 0

    def _user_key(self) -> str:
        """Stable key for a user URL: the handle after /user/, lower-cased so a web-entered
           (lower-cased) URL and a CLI-cased one share a single index entry."""
        parts = [segment for segment in urlparse(self.url).path.split("/") if segment]
        if "user" in parts:
            index = parts.index("user")
            if index + 1 < len(parts):
                return parts[index + 1].casefold()
        return ""

    def _scrape_user_cached(self) -> None:
        """Incrementally crawl a user's uploads using the persistent index, then apply the
           full catalogue from the index. Raises sqlite3.Error if the index is unusable, so the
           caller can fall back to a full crawl."""
        index = AssetIndex()
        user_key = self._user_key()
        crawl_started_at = datetime.now(timezone.utc).isoformat()
        state = index.crawl_state(user_key)
        full = self.options.no_cache or full_crawl_due(
            state["last_full_crawl"] if state else None, self.config.user_cache_refresh_days
            )
        self.callbacks.debug(
            f"Cache {'full crawl' if full else 'incremental crawl'} for user {self.author}",
            "ThePosterDBScraper/scrape"
            )

        new_rows, seen_ids, clean = self._crawl_user_pages(index, user_key, full)

        # Cross-check ThePosterDB's own upload counter: if an incremental crawl's arithmetic
        # doesn't add up, something moved below the stop point (an edit-bumped re-order or a
        # deletion) - promote this run to a full crawl once so nothing is missed.
        if not full and clean and state is not None:
            expected = (state["last_seen_count"] or 0) + new_rows
            if self.user_uploads != expected:
                self.callbacks.debug(
                    f"Upload count for {self.author} changed unexpectedly "
                    f"(ThePosterDB reports {self.user_uploads}, expected {expected}); re-crawling every page",
                    "ThePosterDBScraper/scrape"
                    )
                full = True
                new_rows, seen_ids, clean = self._crawl_user_pages(index, user_key, full=True)

        # Only reconcile/record over a crawl with no failed pages, so an invisible page error
        # never mass-tombstones live assets. A full crawl now stops at the first empty page, which
        # is normally the end of the uploads - but a TPDB markup change could make a mid-catalogue
        # page parse to zero and cut the crawl short, and reconciling then would tombstone
        # everything it didn't reach. So only count it as a full crawl (reconcile + advance the
        # full-crawl timestamp) when it actually covered most of the user's reported uploads;
        # otherwise leave the index alone so the next run retries the full crawl.
        if clean:
            covered = len(seen_ids) >= self.user_uploads * RECONCILE_MIN_COVERAGE
            if full and covered:
                index.reconcile(user_key, seen_ids, crawl_started_at)
            elif full:
                self.callbacks.debug(
                    f"Full crawl for {self.author} saw only {len(seen_ids)} of {self.user_uploads} "
                    f"reported uploads; not tombstoning and retrying a full crawl next run",
                    "ThePosterDBScraper/scrape"
                    )
            index.record_crawl(user_key, full and covered, self.user_uploads)

        if new_rows:
            self.callbacks.cached(new_rows)
            self.callbacks.log(f"🆕 TPDb user • {self.author} | {new_rows} new asset{_plural(new_rows)} added to the cache")

        # Map md5(url) -> asset id for every asset ever recorded for this user (tombstones
        # included), so allow_artist_updates can recognise artwork we applied from this artist.
        self.artist_assets = {
            calculate_md5(row["url"].split("&_cb=")[0]): row["asset_id"]
            for row in index.owned_asset_urls(user_key)
        }

        self._hydrate_from_cache(index, user_key)

    def _crawl_user_pages(self, index: AssetIndex, user_key: str, full: bool):
        """Crawl the user's upload pages, recording each into the index. An incremental crawl
           stops after the first page whose assets are all already indexed. Returns
           (new_rows_recorded, ids_seen_this_crawl, all_pages_succeeded)."""
        known = index.known_ids(user_key)
        seen_ids = set()
        new_rows = 0
        clean = True
        collected = 0
        for user_page in range(self.user_pages):
            # A Stop during a cached crawl must also mark the crawl unclean. The `if clean:` block in
            # _scrape_user_cached gates both reconcile() and record_crawl(), so breaking out without
            # this would tombstone every asset the crawl never reached and advance last_full_crawl
            # over a partial pass.
            if globals.cancel_scrape:
                clean = False
                break
            self.callbacks.progress(
                user_page + 1,
                self.user_pages,
                f"Collecting assets from TPDb user {self.author} • {user_page + 1} of {self.user_pages} page{_plural(self.user_pages)} • {collected} asset{_plural(collected)} collected of {self.user_uploads}"
                )
            page_catalog = []
            ok = self.scrape_user_page(user_page, catalog=page_catalog)
            page_ids = {int(asset["id"]) for asset in page_catalog if str(asset.get("id", "")).isdigit()}
            if ok:
                new_rows += index.record(user_key, page_catalog)
                seen_ids |= page_ids
                collected += len(page_catalog)
            else:
                clean = False
            self.callbacks.debug(f"Processed {user_page + 1} out of {self.user_pages} user pages. Collected {collected} assets so far", "ThePosterDBScraper/scrape")
            # The uploads counter can be higher than the number of assets actually listed, so the
            # page count can overshoot. A page that fetched cleanly but held nothing is the end of
            # the user's uploads - stop here rather than fetching the phantom pages after it.
            if ok and not page_catalog:
                self.callbacks.debug(f"No assets on page {user_page + 1}, the user's uploads end here", "ThePosterDBScraper/scrape")
                break
            if not full and ok and page_is_fully_known(page_ids, known):
                self.callbacks.debug(f"Reached already-indexed uploads at page {user_page + 1}, stopping incremental crawl", "ThePosterDBScraper/scrape")
                break
        return new_rows, seen_ids, clean

    def _hydrate_from_cache(self, index: AssetIndex, user_key: str) -> None:
        """Rebuild the artwork lists from the index, applying this run's filters/exclusions
           exactly as get_posters does, so a cached run produces the same result as a full crawl."""
        self._reset_user_collections()
        cache_buster = f"&_cb={int(time.time())}"
        for i, row in enumerate(index.assets_for_user(user_key)):
            media_type = row["media_type"]
            poster_id = str(row["asset_id"])
            title = row["title"]
            year = row["year"]
            poster_url = f"{row['url']}{cache_buster}"

            if media_type in (FileType.SHOW_COVER.value, FileType.SEASON_COVER.value):
                cached_show_key = (title, year, self.tmdb_id, self.author, ScraperSource.THEPOSTERDB.value)
                file_type = media_type
                season = "Cover" if media_type == FileType.SHOW_COVER.value else row["season"]
                if (self.options.has_no_filters() and file_type in self.config.tpdb_filters) or self.options.has_filter(file_type):
                    if not self.options.is_excluded(poster_id, season if isinstance(season, int) else None, None):
                        self.callbacks.debug(
                            f"{i+1}. ✅ Including {file_type.replace('_', ' ')} for '{title} ({year})'"
                            + (f", Season {season}." if isinstance(season, int) else "."), "ThePosterDBScraper/get_posters")
                        self.tv_artwork.setdefault(cached_show_key, []).append({
                            "url": poster_url,
                            "season": season,
                            "episode": None,
                            "id": poster_id,
                            "file_type": file_type
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(
                            f"{i+1}. ⏩ Skipping {file_type.replace('_', ' ')} for '{title} ({year})'"
                            + (f", Season {season}." if isinstance(season, int) else "")
                            + f" based on exclusions.", "ThePosterDBScraper/get_posters")
                else:
                    self.filtered += 1
                    self.callbacks.debug(
                        f"{i+1}. ⏩ Skipping {file_type.replace('_', ' ')} for '{title} ({year})'"
                        + (f", Season {season}." if isinstance(season, int) else "")
                        + f" based on filters.", "ThePosterDBScraper/get_posters")
            elif media_type == FileType.MOVIE_POSTER.value:
                cached_movie_key = (title, year, self.tmdb_id, self.author, ScraperSource.THEPOSTERDB.value)
                if (self.options.has_no_filters() and FileType.MOVIE_POSTER.value in self.config.tpdb_filters) or self.options.has_filter(FileType.MOVIE_POSTER.value):
                    if not self.options.is_excluded(poster_id):
                        self.callbacks.debug(f"{i+1}. ✅ Including movie poster for '{title} ({year})'.", "ThePosterDBScraper/get_posters")
                        self.movie_artwork.setdefault(cached_movie_key, []).append({
                            "url": poster_url,
                            "id": poster_id,
                            "file_type": FileType.MOVIE_POSTER.value
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(f"{i+1}. ⏩ Skipping movie poster for '{title} ({year})' based on exclusions.", "ThePosterDBScraper/get_posters")
                else:
                    self.filtered += 1
                    self.callbacks.debug(f"{i+1}. ⏩ Skipping movie poster for '{title} ({year})' based on filters.", "ThePosterDBScraper/get_posters")
            elif media_type == FileType.COLLECTION_POSTER.value:
                cached_col_key = (title, self.author, ScraperSource.THEPOSTERDB.value)
                if (self.options.has_no_filters() and FileType.COLLECTION_POSTER.value in self.config.tpdb_filters) or self.options.has_filter(FileType.COLLECTION_POSTER.value):
                    if not self.options.is_excluded(poster_id):
                        self.callbacks.debug(f"{i+1}. ✅ Including collection poster for '{title}'.", "ThePosterDBScraper/get_posters")
                        self.collection_artwork.setdefault(cached_col_key, []).append({
                            "url": poster_url,
                            "id": poster_id,
                            "file_type": FileType.COLLECTION_POSTER.value
                        })
                    else:
                        self.exclusions += 1
                        self.callbacks.debug(f"{i+1}. ⏩ Skipping collection poster for '{title}' based on exclusions.", "ThePosterDBScraper/get_posters")
                else:
                    self.filtered += 1
                    self.callbacks.debug(f"{i+1}. ⏩ Skipping collection poster for '{title}' based on filters.", "ThePosterDBScraper/get_posters")

        self.skipped = self.exclusions + self.filtered + self.errored
        num_assets = (
            sum(len(v) for v in self.collection_artwork.values())
            + sum(len(v) for v in self.movie_artwork.values())
            + sum(len(v) for v in self.tv_artwork.values())
        )
        self.total = num_assets + self.skipped
        self.callbacks.debug(f"---------> Total assets applied from cache: {num_assets} of {self.user_uploads}", "ThePosterDBScraper/scrape")
