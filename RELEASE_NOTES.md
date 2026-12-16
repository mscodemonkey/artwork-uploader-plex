### New Features & Improvements

* **Sonarr & Radarr Webhook Enhancements**
  * **Webhook Event Coalescing:** Multiple Sonarr episode webhooks arriving for the same show within the apply delay window now merge into a single batch, avoiding duplicate runs and properly distinguishing mixed new/upgraded episode imports.
  * **Movie Upgrade Overlay Refreshes:** Radarr upgrade notifications now check for staged posters carrying the Kometa `Overlay` label (respecting movie folder paths and alternate Plex titles) and automatically queue a targeted Kometa overlay refresh.
  * **Improved Upgrade & Logging Behavior:** Upgrades without staged Kometa assets now fall through cleanly to the ThePosterDB user cache pipeline across all storage modes, and staged-asset webhook runs open a dedicated log file and record a Run History entry.
* **Accurate Kometa Run Trigger Attribution**
  * Automated Kometa runs now record the specific upstream source that queued them (`Bulk import`, `Scrape`, `Upload`, `Webhook`, or `Multiple` when different sources coalesce during the debounce window) instead of labeling every automated run as `Automatic`.
  * CLI scrapes and bulk imports attribute their triggered Kometa runs to `Scrape` or `Bulk import` while preserving `CLI` as the trigger on the parent run.
* **Run History UI & Navigation**
  * **Cleaner Labels:** `kometa_operations` / `kometa_overlays` display as **Kometa Operations** / **Kometa Overlays**, and `.txt` bulk runs display as **Bulk Import** with the filename shown on hover.
  * **Click-to-Open Bulk Files:** Clicking a **Bulk Import** entry in Run History jumps directly to the Bulk Import tab and loads that file.
  * Updated the Run History legend popover with icons and labels for all new Kometa trigger types.

### Bug Fixes

* Fixed year-matching in `KometaRunner` (`match_key` and `parse_overlays_log`) when media titles already include `(YYYY)` in their name, preventing duplicate `(YYYY) (YYYY)` formatting in logs and improving overlay log parsing.
* Improved webhook retry status messages to specify the exact show/movie and missing season or episode (`SxxExx`) still waiting to be scanned into Plex.
* Updated `README.md` with documentation for Radarr/Sonarr movie and TV upgrade overlay refreshes and webhook usage without configured TPDb users.