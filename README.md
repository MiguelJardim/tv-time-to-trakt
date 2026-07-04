# TV Time → Trakt Importer

Converts a TV Time GDPR data export into a CSV file for Trakt's import system.
Produces one row per watch event (including rewatches) with the correct episode-level ID and timestamp.

## Why episode-level IDs matter

Trakt's CSV format has no season/episode-number columns.  
Using `type=show` marks **all** episodes of a show watched at the same timestamp — wrong dates and duplicates.  
Using `type=episode` with an episode-level ID records each viewing precisely.

See [TRAKT_CSV_FORMAT.md](TRAKT_CSV_FORMAT.md) for details.

## Setup

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Create a Trakt API application
#    https://trakt.tv/oauth/applications
#    (only a Client ID is needed — no secret required)

# 3. Configure
cp config.example.yaml config.yaml
# Edit config.yaml with your Trakt client ID and GDPR export path
```

## Usage

```bash
# Run using config.yaml (recommended)
python tv_time_to_trakt.py

# Or pass options directly
python tv_time_to_trakt.py \
  --trakt-client-id YOUR_ID \
  --data-dir /path/to/gdpr-export

# First-watch only (skip rewatches)
python tv_time_to_trakt.py --no-rewatches
```

## Configuration options

All options can be set in `config.yaml` or passed as CLI flags (CLI takes precedence).

| Option | Config key | CLI flag | Default |
|---|---|---|---|
| Trakt client ID | `trakt_client_id` | `--trakt-client-id` | — |
| GDPR export path | `data_dir` | `--data-dir` | — |
| Output directory | `output_dir` | `--output-dir` | `.` |
| Content type | `content_type` | `--content-type` | `shows` |
| Include rewatches | `include_rewatches` | `--no-rewatches` | `true` |
| Episode ID type | `id_preference` | `--id-preference` | `trakt` |

## Output files

| File | Description |
|---|---|
| `trakt_import.csv` | Upload this to https://trakt.tv/import |
| `trakt_import.log` | Detailed execution log |
| `unmatched_episodes.txt` | Episodes not found on Trakt (if any) |
| `show_id_cache.json` | Cached show lookups (speeds up re-runs) |
| `episode_id_cache.json` | Cached episode lookups (speeds up re-runs) |

## How it works

1. **Load events** from `tracking-prod-records-v2.csv` (one row per watch/rewatch)
2. **Resolve shows** via `GET /search/tvdb/{s_id}?type=show` using the TVDB show ID embedded in the export
3. **Fetch episode IDs** via `GET /shows/{id}/seasons?extended=episodes`
4. **Fallback matching** for anime/special episodes where TV Time and Trakt number differently — uses the TVDB episode ID from the export to find the correct Trakt episode ID directly
5. **Write CSV** — one row per event, exact duplicate `(id, timestamp)` pairs dropped

All API results are cached so re-runs are fast (~0 API calls if nothing changed).

## TV Time GDPR export

Download from: TV Time → Profile → Settings → Privacy → Request My Data

The primary source is `tracking-prod-records-v2.csv`:
- One row per watch or rewatch event
- Columns used: `key`, `created_at`, `s_id`, `season_number`, `episode_number`, `episode_id`, `series_name`
- Fallback to `seen_episode_source.csv` / `rewatched_episode.csv` if primary is absent

## Uploading to Trakt

1. Go to https://trakt.tv/import
2. Upload `trakt_import.csv`
3. Review the preview — spot-check a few episodes for correct dates
4. Confirm

**Tip:** Test with a 20-row slice first. Imports can be undone at Settings → Data → Import History.

## Troubleshooting

**0 events loaded from primary source**  
The script falls back to the summary CSV files and logs a warning. Check that `tracking-prod-records-v2.csv` is present in your GDPR export directory.

**Shows listed in unmatched_episodes.txt**  
Most are S00E00 phantom entries or double-episodes that Trakt merges into one. These are normal and don't affect the main import.

**API rate limit errors**  
Increase `TRAKT_REQUEST_DELAY` in the script (default: 0.25 s). Trakt allows 1000 requests per 5 minutes.
