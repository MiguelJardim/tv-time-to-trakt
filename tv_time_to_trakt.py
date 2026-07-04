#!/usr/bin/env python3
"""
TV Time to Trakt Episode-Level CSV Import Generator

Converts TV Time GDPR export data to Trakt's import CSV format, producing
one row per watch event with type='episode' and the correct episode-level ID.

WHY THE OLD APPROACH WAS BROKEN
  The previous version used type='show', which marks the ENTIRE show watched
  at one timestamp — so every episode got the same date and each additional row
  for the same show re-marked all its episodes (duplicates + wrong dates).
  Trakt's CSV format has NO season/episode-number columns; the only way to
  record a specific episode is via an episode-level ID + type='episode'.

KEY DESIGN DECISIONS
  - Single source of truth: tracking-prod-records-v2.csv (one row per real
    watch event, rewatches as separate rows with distinct timestamps, 2017–2026)
  - Show resolution via embedded TVDB ID (s_id field) — not name-search —
    so the right show is always matched
  - Episode-level Trakt IDs fetched via the seasons API, cached for re-runs
  - ~260 total API calls (~130 show lookups + ~130 episode fetches); ~33 s
    at the default 0.25 s rate-limit delay

USAGE
  # Using a config file (recommended):
  cp config.example.yaml config.yaml
  # Edit config.yaml with your settings
  python tv_time_to_trakt.py

  # Or pass options directly:
  python tv_time_to_trakt.py --trakt-client-id YOUR_ID --data-dir /path/to/export

SETUP
    1. Create a Trakt application: https://trakt.tv/oauth/applications
    2. pip install -r requirements.txt
    3. Copy config.example.yaml → config.yaml and fill in your values
    4. Upload the generated trakt_import.csv to https://trakt.tv/import
       (test with a 20-row slice first; undo available at Settings → Data)
"""

import argparse
import csv
import json
import logging
import os
import sys
import time
from typing import Dict, List, Optional, Set, Tuple

try:
    import pandas as pd
    import requests
    import yaml
except ImportError as exc:
    missing = str(exc).split("'")[1] if "'" in str(exc) else str(exc)
    print(f"Error: Required package missing: {missing}")
    print("Install with: pip install -r requirements.txt")
    sys.exit(1)

# ============================================================================
# CONSTANTS
# ============================================================================

TRAKT_API_BASE = "https://api.trakt.tv"
TRAKT_REQUEST_DELAY = 0.25  # seconds between requests (budget: 1000/5 min)
REQUEST_TIMEOUT = 15

# Primary data source — the real per-episode event log in TV Time's GDPR export.
PRIMARY_SOURCE = "tracking-prod-records-v2.csv"

FALLBACK_SOURCES = [
    {
        "file": "seen_episode_source.csv",
        "show_field": "tv_show_name",
        "season_field": "episode_season_number",
        "episode_field": "episode_number",
        "ts_field": "created_at",
    },
    {
        "file": "rewatched_episode.csv",
        "show_field": "tv_show_name",
        "season_field": "episode_season_number",
        "episode_field": "episode_number",
        "ts_field": "created_at",
    },
    {
        "file": "watched_on_episode.csv",
        "show_field": "tv_show_name",
        "season_field": "episode_season_number",
        "episode_field": "episode_number",
        "ts_field": "created_at",
    },
]

OUTPUT_FILE = "trakt_import.csv"
LOG_FILE = "trakt_import.log"
SHOW_CACHE_FILE = "show_id_cache.json"
EPISODE_CACHE_FILE = "episode_id_cache.json"
UNMATCHED_FILE = "unmatched_episodes.txt"

# ============================================================================
# LOGGING
# ============================================================================

def setup_logging(log_file: str) -> logging.Logger:
    logger = logging.getLogger(__name__)
    logger.setLevel(logging.DEBUG)

    fh = logging.FileHandler(log_file)
    fh.setLevel(logging.DEBUG)

    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)

    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s",
                             datefmt="%Y-%m-%d %H:%M:%S")
    fh.setFormatter(fmt)
    ch.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ============================================================================
# CONFIG
# ============================================================================

def load_config(path: str) -> dict:
    """Load settings from a YAML config file. Returns {} if the file is absent."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return yaml.safe_load(f) or {}
    except Exception as e:
        print(f"Error reading config file {path}: {e}")
        sys.exit(1)


# ============================================================================
# TRAKT API
# ============================================================================

def _headers(client_id: str) -> dict:
    return {
        "trakt-api-version": "2",
        "trakt-api-key": client_id,
        "Content-Type": "application/json",
    }


def search_show_by_tvdb(tvdb_id: str, client_id: str,
                         logger: logging.Logger) -> Optional[dict]:
    """
    Resolve a TVDB show ID to Trakt show metadata.

    Uses GET /search/tvdb/{id}?type=show — deterministic, no name ambiguity.
    Returns a dict with keys: trakt, tvdb, imdb, tmdb, name, year.
    """
    try:
        url = f"{TRAKT_API_BASE}/search/tvdb/{tvdb_id}?type=show"
        resp = requests.get(url, headers=_headers(client_id), timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        results = resp.json()
        if not results:
            return None
        show = results[0].get("show", {})
        ids = show.get("ids", {})
        return {
            "trakt": str(ids["trakt"]) if ids.get("trakt") else None,
            "tvdb": ids.get("tvdb"),
            "imdb": ids.get("imdb"),
            "tmdb": ids.get("tmdb"),
            "name": show.get("title"),
            "year": show.get("year"),
        }
    except requests.RequestException as e:
        logger.warning(f"API error for TVDB {tvdb_id}: {e}")
        return None


def search_show_by_name(name: str, client_id: str,
                         logger: logging.Logger) -> Optional[dict]:
    """
    Fallback: resolve a show by name via /search/show.

    Less reliable than TVDB-ID lookup (takes first result). Used only when
    the event record has no s_id, e.g., from older fallback CSV sources.
    """
    try:
        resp = requests.get(
            f"{TRAKT_API_BASE}/search/show",
            headers=_headers(client_id),
            params={"query": name},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        results = resp.json()
        if not results:
            return None
        show = results[0].get("show", {})
        ids = show.get("ids", {})
        return {
            "trakt": str(ids["trakt"]) if ids.get("trakt") else None,
            "tvdb": ids.get("tvdb"),
            "imdb": ids.get("imdb"),
            "tmdb": ids.get("tmdb"),
            "name": show.get("title"),
            "year": show.get("year"),
        }
    except requests.RequestException as e:
        logger.warning(f"API error searching for '{name}': {e}")
        return None


def fetch_episode_ids(trakt_show_id: str, client_id: str,
                       logger: logging.Logger) -> dict:
    """
    Fetch all episode IDs for a show via GET /shows/{id}/seasons?extended=episodes.

    Returns {"season:episode": {"trakt": "...", "tvdb": "...", "imdb": "...", "tmdb": "..."}}
    """
    try:
        url = f"{TRAKT_API_BASE}/shows/{trakt_show_id}/seasons?extended=episodes"
        resp = requests.get(url, headers=_headers(client_id), timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        ep_map: dict = {}
        for season in resp.json():
            snum = season.get("number")
            for ep in season.get("episodes", []):
                enum = ep.get("number")
                ids = ep.get("ids", {})
                ep_map[f"{snum}:{enum}"] = {
                    "trakt": str(ids["trakt"]) if ids.get("trakt") else "",
                    "tvdb":  str(ids["tvdb"])  if ids.get("tvdb")  else "",
                    "imdb":  ids.get("imdb") or "",
                    "tmdb":  str(ids["tmdb"])  if ids.get("tmdb")  else "",
                }
        return ep_map
    except requests.RequestException as e:
        logger.warning(f"API error fetching episodes for show {trakt_show_id}: {e}")
        return {}


# ============================================================================
# CACHE
# ============================================================================

def load_json_cache(path: str, logger: logging.Logger) -> dict:
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
            logger.info(f"Loaded cache: {path} ({len(data)} entries)")
            return data
        except Exception as e:
            logger.warning(f"Failed to load cache {path}: {e}")
    return {}


def save_json_cache(path: str, data: dict, logger: logging.Logger) -> None:
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        logger.debug(f"Saved cache: {path} ({len(data)} entries)")
    except Exception as e:
        logger.warning(f"Failed to save cache {path}: {e}")


def migrate_show_cache(raw: dict, logger: logging.Logger) -> dict:
    """
    Migrate old-format show cache (keyed by name) to new format (keyed by TVDB ID).

    Name-keyed entries are preserved so existing name-based lookups still work.
    """
    migrated = dict(raw)
    added = 0
    for key, val in raw.items():
        if val is None:
            continue
        tvdb = val.get("tvdb")
        if tvdb and not str(key).lstrip("-").isdigit():
            tvdb_str = str(tvdb)
            if tvdb_str not in migrated:
                migrated[tvdb_str] = val
                added += 1
    if added:
        logger.info(f"Migrated {added} name-keyed cache entries to TVDB-ID keys")
    return migrated


# ============================================================================
# DATA LOADING
# ============================================================================

def clean_int(value) -> Optional[int]:
    """Coerce a possibly-float/NaN CSV cell (e.g. '1.0', 1.0, '') to int, else None.

    pandas infers season_number / episode_number as float64 when some rows in the
    same column are blank (NaN), so a season value like 1 arrives as 1.0 — and
    str(1.0).isdigit() is False.  This helper handles that transparently.
    """
    try:
        s = str(value).strip()
        if not s or s.lower() == "nan":
            return None
        return int(float(s))
    except (TypeError, ValueError):
        return None


def parse_timestamp(value, logger: logging.Logger) -> str:
    """Parse any timestamp format to ISO 8601 with Z suffix."""
    if value is None:
        return "unknown"
    try:
        s = str(value).strip()
        if not s or s in ("nan", "None", ""):
            return "unknown"
        if s.lstrip("-").replace(".", "", 1).isdigit():
            dt = pd.to_datetime(float(s), unit="s", utc=True)
        else:
            dt = pd.to_datetime(s, utc=True)
        iso = dt.isoformat()
        return iso.replace("+00:00", "Z") if not iso.endswith("Z") else iso
    except Exception as e:
        logger.debug(f"Failed to parse timestamp '{value}': {e}")
        return "unknown"


def load_v2_events(
    data_dir: str,
    logger: logging.Logger,
    include_rewatches: bool = True,
) -> List[dict]:
    """
    Load real per-episode watch events from tracking-prod-records-v2.csv.

    When include_rewatches=False, only 'watch-episode' rows are kept and
    'rewatch-episode' rows are dropped, producing a first-watch-only import.

    Returns list of dicts: {s_id, series_name, season, episode, watched_at, tvdb_episode_id}
    """
    path = os.path.join(data_dir, PRIMARY_SOURCE)
    if not os.path.exists(path):
        logger.warning(f"Primary source not found: {path}")
        return []

    logger.info(f"Loading primary source: {PRIMARY_SOURCE}")
    df = pd.read_csv(path, low_memory=False, dtype=str)
    df.columns = df.columns.str.strip().str.lower()

    total = len(df)
    if include_rewatches:
        mask = (
            df["key"].str.startswith("watch-episode")
            | df["key"].str.startswith("rewatch-episode")
        )
    else:
        mask = df["key"].str.startswith("watch-episode")
    df = df[mask].copy()
    logger.info(
        f"  {len(df)} {'watch+rewatch' if include_rewatches else 'first-watch'} "
        f"events (from {total} total rows)"
    )

    events: List[dict] = []
    for _, row in df.iterrows():
        try:
            season = clean_int(row.get("season_number"))
            episode = clean_int(row.get("episode_number"))
            s_id_int = clean_int(row.get("s_id"))
            s_id = str(s_id_int) if s_id_int is not None else ""
            series_name = str(row.get("series_name", "")).strip()
            ts = parse_timestamp(row.get("created_at"), logger)
            tvdb_ep_id = str(clean_int(row.get("episode_id")) or "")

            if not series_name or season is None or episode is None:
                continue

            events.append({
                "s_id": s_id,
                "series_name": series_name,
                "season": season,
                "episode": episode,
                "watched_at": ts,
                "tvdb_episode_id": tvdb_ep_id,
            })
        except Exception as e:
            logger.debug(f"Error parsing v2 row: {e}")

    logger.info(f"  → {len(events)} valid events loaded")
    return events


def load_fallback_events(data_dir: str, logger: logging.Logger) -> List[dict]:
    """
    Load from fallback CSV sources for exports that lack tracking-prod-records-v2.csv.

    De-duplicates by (series_name, season, episode, watched_at) across sources.
    """
    events: List[dict] = []
    seen: Set[tuple] = set()

    for src in FALLBACK_SOURCES:
        path = os.path.join(data_dir, src["file"])
        if not os.path.exists(path):
            continue
        try:
            df = pd.read_csv(path, low_memory=False)
            df.columns = df.columns.str.strip().str.lower()
            logger.info(f"Loading fallback: {src['file']} ({len(df)} rows)")
            for _, row in df.iterrows():
                name = str(row.get(src["show_field"], "")).strip()
                season = str(row.get(src["season_field"], "")).strip()
                episode = str(row.get(src["episode_field"], "")).strip()
                ts = parse_timestamp(row.get(src["ts_field"]), logger)
                if not name or not season.isdigit() or not episode.isdigit():
                    continue
                key = (name.lower(), season, episode, ts)
                if key in seen:
                    continue
                seen.add(key)
                events.append({
                    "s_id": "",
                    "series_name": name,
                    "season": int(season),
                    "episode": int(episode),
                    "watched_at": ts,
                    "tvdb_episode_id": "",
                })
        except Exception as e:
            logger.warning(f"Failed to load {src['file']}: {e}")

    logger.info(f"Fallback sources total: {len(events)} unique events")
    return events


# ============================================================================
# RESOLUTION
# ============================================================================

def resolve_shows(
    events: List[dict],
    client_id: str,
    show_cache: dict,
    cache_path: str,
    logger: logging.Logger,
) -> dict:
    """
    Resolve each unique show to its Trakt metadata.

    Lookup key = s_id (TVDB ID) if present, else series_name.
    Results are stored in show_cache under that key.
    Cache is written to disk every 10 lookups and at the end.
    """
    to_resolve: dict = {}
    for ev in events:
        if ev["s_id"]:
            key, method = ev["s_id"], "tvdb"
        else:
            key, method = ev["series_name"], "name"
        if key not in to_resolve:
            to_resolve[key] = (method, ev["series_name"])

    new_keys = [k for k in to_resolve if k not in show_cache or show_cache[k] is None]
    logger.info(
        f"Show resolution: {len(to_resolve)} unique shows, "
        f"{len(new_keys)} need API lookup"
    )

    for i, key in enumerate(new_keys, 1):
        method, display_name = to_resolve[key]
        logger.info(f"  [{i}/{len(new_keys)}] '{display_name}' (key={key}, method={method})")

        if method == "tvdb":
            result = search_show_by_tvdb(key, client_id, logger)
            if not result:
                logger.info(f"    TVDB {key} not found; trying name search for '{display_name}'")
                result = search_show_by_name(display_name, client_id, logger)
                time.sleep(TRAKT_REQUEST_DELAY)
        else:
            result = search_show_by_name(display_name, client_id, logger)

        show_cache[key] = result
        if result:
            logger.info(f"    → {result['name']} ({result['year']}) trakt={result['trakt']}")
        else:
            logger.warning(f"    → NOT FOUND on Trakt")

        time.sleep(TRAKT_REQUEST_DELAY)
        if i % 10 == 0:
            save_json_cache(cache_path, show_cache, logger)

    save_json_cache(cache_path, show_cache, logger)
    return show_cache


def resolve_unmatched_by_tvdb(
    events: List[dict],
    show_cache: dict,
    ep_cache: dict,
    cache_path: str,
    client_id: str,
    logger: logging.Logger,
) -> dict:
    """
    Final-pass resolution for episodes that season:episode lookup can't match.

    TV Time and Trakt sometimes disagree on episode counts (double episodes,
    season finales, specials numbered E00).  For every event that would still
    fail both the season:episode cache lookup AND the tvdb_ep_lookup fallback,
    this function calls GET /search/tvdb/{tvdb_ep_id}?type=episode to find the
    correct Trakt episode ID directly.
    """
    tvdb_ep_lookup: Set[str] = set()
    for show_eps in ep_cache.values():
        for ep_data in show_eps.values():
            tvdb_ep = ep_data.get("tvdb")
            if tvdb_ep:
                tvdb_ep_lookup.add(str(tvdb_ep))

    seen_tvdb: Set[str] = set()
    to_resolve: List[Tuple[str, str, str, dict]] = []
    for ev in events:
        cache_key = ev["s_id"] if ev["s_id"] else ev["series_name"]
        show = show_cache.get(cache_key)
        if not show or not show.get("trakt"):
            continue
        trakt_show_id = show["trakt"]
        ep_key = f"{ev['season']}:{ev['episode']}"
        if ep_cache.get(trakt_show_id, {}).get(ep_key):
            continue
        tvdb_ep_id = ev.get("tvdb_episode_id", "")
        if not tvdb_ep_id or tvdb_ep_id in tvdb_ep_lookup:
            continue
        if tvdb_ep_id in seen_tvdb:
            continue
        seen_tvdb.add(tvdb_ep_id)
        to_resolve.append((trakt_show_id, ep_key, tvdb_ep_id, ev))

    if not to_resolve:
        return ep_cache

    logger.info(f"  Direct TVDB episode lookup: {len(to_resolve)} episodes need API search")
    for trakt_show_id, ep_key, tvdb_ep_id, ev in to_resolve:
        label = f"{ev['series_name']} S{ev['season']:02d}E{ev['episode']:02d}"
        try:
            url = f"{TRAKT_API_BASE}/search/tvdb/{tvdb_ep_id}?type=episode"
            resp = requests.get(url, headers=_headers(client_id), timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            results = resp.json()
            if results:
                ep_obj = results[0].get("episode", {})
                ids = ep_obj.get("ids", {})
                ep_data = {
                    "trakt": str(ids["trakt"]) if ids.get("trakt") else "",
                    "tvdb":  str(ids["tvdb"])  if ids.get("tvdb")  else "",
                    "imdb":  ids.get("imdb") or "",
                    "tmdb":  str(ids["tmdb"])  if ids.get("tmdb")  else "",
                }
                ep_cache.setdefault(trakt_show_id, {})[ep_key] = ep_data
                logger.info(f"    ✓ {label} → trakt_ep={ids.get('trakt')}")
            else:
                logger.info(f"    ✗ {label} (TVDB {tvdb_ep_id}) not found on Trakt")
        except requests.RequestException as e:
            logger.warning(f"    API error for TVDB ep {tvdb_ep_id} ({label}): {e}")
        time.sleep(TRAKT_REQUEST_DELAY)

    save_json_cache(cache_path, ep_cache, logger)
    return ep_cache


def resolve_episodes(
    events: List[dict],
    show_cache: dict,
    client_id: str,
    ep_cache: dict,
    cache_path: str,
    logger: logging.Logger,
) -> dict:
    """
    Fetch episode-level IDs for all resolved shows.

    For each show with a Trakt ID that isn't yet in ep_cache, calls
    GET /shows/{trakt_id}/seasons?extended=episodes and caches the result.
    """
    needed_trakt_ids: Set[str] = set()
    for ev in events:
        key = ev["s_id"] if ev["s_id"] else ev["series_name"]
        show = show_cache.get(key)
        if show and show.get("trakt"):
            needed_trakt_ids.add(show["trakt"])

    to_fetch = [tid for tid in sorted(needed_trakt_ids) if tid not in ep_cache]
    logger.info(
        f"Episode resolution: {len(needed_trakt_ids)} shows resolved, "
        f"{len(to_fetch)} need episode fetch"
    )

    for i, trakt_id in enumerate(to_fetch, 1):
        logger.info(f"  [{i}/{len(to_fetch)}] Fetching episodes for Trakt show {trakt_id}")
        ep_map = fetch_episode_ids(trakt_id, client_id, logger)
        ep_cache[trakt_id] = ep_map
        logger.info(f"    → {len(ep_map)} episodes cached")
        time.sleep(TRAKT_REQUEST_DELAY)
        if i % 10 == 0:
            save_json_cache(cache_path, ep_cache, logger)

    save_json_cache(cache_path, ep_cache, logger)
    return ep_cache


# ============================================================================
# CSV GENERATION
# ============================================================================

def generate_trakt_csv(
    events: List[dict],
    show_cache: dict,
    ep_cache: dict,
    output_file: str,
    id_preference: str,
    logger: logging.Logger,
) -> Tuple[int, List[str]]:
    """
    Write Trakt import CSV: one row per watch event with type='episode'.

    Output format (per Trakt's official CSV spec):
        trakt_id,type,watched_at
        12345678,episode,2023-10-25T02:30:14Z

    If an episode lacks the preferred ID type, falls back through:
        trakt → tvdb → tmdb → imdb.
    Exact-duplicate (id, watched_at) rows are dropped defensively.

    Returns (rows_written, unmatched_descriptions).
    """
    id_fallback_chain = list(dict.fromkeys([id_preference, "trakt", "tvdb", "tmdb", "imdb"]))
    col_name = f"{id_preference}_id"

    tvdb_ep_lookup: dict = {}
    for show_eps in ep_cache.values():
        for ep_data in show_eps.values():
            tvdb_ep = ep_data.get("tvdb")
            if tvdb_ep and str(tvdb_ep) not in tvdb_ep_lookup:
                tvdb_ep_lookup[str(tvdb_ep)] = ep_data

    rows: List[dict] = []
    unmatched: List[str] = []
    seen_exact: Set[tuple] = set()

    for ev in events:
        cache_key = ev["s_id"] if ev["s_id"] else ev["series_name"]
        show = show_cache.get(cache_key)

        if not show:
            unmatched.append(
                f"{ev['series_name']} S{ev['season']:02d}E{ev['episode']:02d} — show not resolved"
            )
            continue

        trakt_show_id = show.get("trakt")
        if not trakt_show_id:
            unmatched.append(
                f"{ev['series_name']} S{ev['season']:02d}E{ev['episode']:02d} — no Trakt ID for show"
            )
            continue

        ep_key = f"{ev['season']}:{ev['episode']}"
        ep_ids = ep_cache.get(trakt_show_id, {}).get(ep_key)

        if not ep_ids:
            tvdb_ep_id = ev.get("tvdb_episode_id", "")
            if tvdb_ep_id:
                ep_ids = tvdb_ep_lookup.get(tvdb_ep_id)
                if ep_ids:
                    logger.debug(
                        f"  Matched via TVDB ep id {tvdb_ep_id}: "
                        f"{ev['series_name']} S{ev['season']}E{ev['episode']}"
                    )

        if not ep_ids:
            unmatched.append(
                f"{ev['series_name']} S{ev['season']:02d}E{ev['episode']:02d} — "
                f"episode not found in Trakt's episode list "
                f"(show='{show.get('name')}', trakt_show={trakt_show_id})"
            )
            continue

        id_val = None
        for id_type in id_fallback_chain:
            candidate = ep_ids.get(id_type)
            if candidate and str(candidate).strip():
                id_val = str(candidate).strip()
                if id_type != id_preference:
                    logger.debug(
                        f"  Using {id_type} ID (not {id_preference}) for "
                        f"{ev['series_name']} S{ev['season']}E{ev['episode']}"
                    )
                break

        if not id_val:
            unmatched.append(
                f"{ev['series_name']} S{ev['season']:02d}E{ev['episode']:02d} — no valid episode ID"
            )
            continue

        exact_key = (id_val, ev["watched_at"])
        if exact_key in seen_exact:
            logger.debug(f"Dropping exact duplicate: {ev['series_name']} {ep_key} @ {ev['watched_at']}")
            continue
        seen_exact.add(exact_key)

        rows.append({col_name: id_val, "type": "episode", "watched_at": ev["watched_at"]})

    if not rows:
        logger.error("No valid rows to write. Check log for details.")
        return 0, unmatched

    try:
        with open(output_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[col_name, "type", "watched_at"])
            writer.writeheader()
            writer.writerows(rows)
        logger.info(f"✓ Wrote {len(rows)} episode rows to {output_file}")
    except Exception as e:
        logger.error(f"Failed to write CSV: {e}")
        return 0, unmatched

    return len(rows), unmatched


# ============================================================================
# MAIN
# ============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Convert TV Time GDPR export to Trakt episode-level import CSV",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES:
  # Config file (recommended — copy config.example.yaml → config.yaml):
  python tv_time_to_trakt.py

  # Or pass options directly:
  python tv_time_to_trakt.py \\
    --trakt-client-id abc123def456 \\
    --data-dir ./gdpr-export

  # First-watch only (skip rewatches):
  python tv_time_to_trakt.py --no-rewatches

NEXT STEPS:
  1. Upload trakt_import.csv to https://trakt.tv/import
  2. Review the preview — spot-check a known episode's date and show
  3. Trakt de-duplicates automatically; undo available at Settings → Data
        """,
    )
    parser.add_argument(
        "--config", default=None, metavar="FILE",
        help="Path to YAML config file (default: config.yaml if present)",
    )
    parser.add_argument(
        "--trakt-client-id", default=None,
        help="Trakt API client ID (create at https://trakt.tv/oauth/applications)",
    )
    parser.add_argument(
        "--data-dir", default=None,
        help="Path to TV Time GDPR export directory",
    )
    parser.add_argument(
        "--output-dir", default=None,
        help="Directory for output files (default: current directory)",
    )
    parser.add_argument(
        "--content-type", choices=["shows", "movies", "both"], default=None,
        help="What to import: shows, movies, or both (default: shows; movies not yet implemented)",
    )
    parser.add_argument(
        "--no-rewatches", action="store_true", default=False,
        help="Exclude rewatch events and import first watches only",
    )
    parser.add_argument(
        "--id-preference", choices=["trakt", "tvdb", "tmdb", "imdb"], default=None,
        help="Episode ID type to use in the CSV (default: trakt)",
    )
    parser.add_argument(
        "--show-cache", default=None,
        help=f"Show ID cache file (default: {SHOW_CACHE_FILE})",
    )
    parser.add_argument(
        "--episode-cache", default=None,
        help=f"Episode ID cache file (default: {EPISODE_CACHE_FILE})",
    )

    args = parser.parse_args()

    # Locate and load config file
    config_path = args.config
    if config_path is None and os.path.exists("config.yaml"):
        config_path = "config.yaml"
    config = load_config(config_path) if config_path else {}

    # Resolve settings: explicit CLI flag > config file > built-in default
    trakt_client_id = args.trakt_client_id or config.get("trakt_client_id")
    data_dir         = args.data_dir         or config.get("data_dir")
    output_dir       = args.output_dir       or config.get("output_dir", ".")
    id_pref          = args.id_preference    or config.get("id_preference", "trakt")
    content_type     = args.content_type     or config.get("content_type", "shows")
    show_cache_file  = args.show_cache       or config.get("show_cache", SHOW_CACHE_FILE)
    ep_cache_file    = args.episode_cache    or config.get("episode_cache", EPISODE_CACHE_FILE)
    # --no-rewatches flag always wins; otherwise use config (default: True)
    include_rewatches = False if args.no_rewatches else config.get("include_rewatches", True)

    if id_pref not in ("trakt", "tvdb", "tmdb", "imdb"):
        print(f"Error: id_preference must be one of: trakt, tvdb, tmdb, imdb (got '{id_pref}')")
        sys.exit(1)

    if not trakt_client_id:
        print("Error: trakt_client_id is required.")
        print("  Set it in config.yaml or pass --trakt-client-id YOUR_ID")
        sys.exit(1)
    if not data_dir:
        print("Error: data_dir is required.")
        print("  Set it in config.yaml or pass --data-dir /path/to/export")
        sys.exit(1)

    os.makedirs(output_dir, exist_ok=True)

    log_path     = os.path.join(output_dir, LOG_FILE)
    output_path  = os.path.join(output_dir, OUTPUT_FILE)
    show_cache_p = os.path.join(output_dir, show_cache_file)
    ep_cache_p   = os.path.join(output_dir, ep_cache_file)
    unmatched_p  = os.path.join(output_dir, UNMATCHED_FILE)

    logger = setup_logging(log_path)
    logger.info("=" * 70)
    logger.info("TV Time → Trakt Episode-Level CSV Generator")
    logger.info("=" * 70)
    logger.info(f"Data dir          : {data_dir}")
    logger.info(f"Output dir        : {output_dir}")
    logger.info(f"Content type      : {content_type}")
    logger.info(f"Include rewatches : {include_rewatches}")
    logger.info(f"ID column         : {id_pref}_id")

    if content_type in ("movies", "both"):
        logger.warning("⚠  Movie import is not yet implemented; only TV shows will be processed.")

    try:
        # ── Step 1: Load watch events ─────────────────────────────────────
        logger.info("-" * 70)
        events = load_v2_events(data_dir, logger, include_rewatches=include_rewatches)
        if not events:
            primary_path = os.path.join(data_dir, PRIMARY_SOURCE)
            if os.path.exists(primary_path):
                logger.warning(
                    f"⚠  Primary source {PRIMARY_SOURCE} exists but yielded 0 valid "
                    "events — possible schema change or all rows failed validation. "
                    "Falling back to summary sources (dates/rewatches will be degraded)."
                )
            else:
                logger.info("Primary source missing; trying fallback sources...")
            events = load_fallback_events(data_dir, logger)
        if not events:
            logger.error("No watch events found. Check data_dir.")
            sys.exit(1)
        logger.info(f"Total events to process: {len(events)}")

        # ── Step 2: Load + migrate caches ────────────────────────────────
        logger.info("-" * 70)
        raw_show_cache = load_json_cache(show_cache_p, logger)
        show_cache = migrate_show_cache(raw_show_cache, logger)
        ep_cache = load_json_cache(ep_cache_p, logger)

        # ── Step 3: Resolve shows ─────────────────────────────────────────
        logger.info("-" * 70)
        show_cache = resolve_shows(
            events, trakt_client_id, show_cache, show_cache_p, logger
        )

        # ── Step 4: Resolve episodes ──────────────────────────────────────
        logger.info("-" * 70)
        ep_cache = resolve_episodes(
            events, show_cache, trakt_client_id, ep_cache, ep_cache_p, logger
        )

        # ── Step 5: Direct TVDB episode lookup for remaining mismatches ──
        logger.info("-" * 70)
        ep_cache = resolve_unmatched_by_tvdb(
            events, show_cache, ep_cache, ep_cache_p, trakt_client_id, logger
        )

        # ── Step 6: Write CSV ─────────────────────────────────────────────
        logger.info("-" * 70)
        count, unmatched = generate_trakt_csv(
            events, show_cache, ep_cache, output_path, id_pref, logger
        )

        if unmatched:
            unique_unmatched = sorted(set(unmatched))
            with open(unmatched_p, "w") as f:
                f.write(f"# {len(unique_unmatched)} unique unmatched watch events\n\n")
                for line in unique_unmatched:
                    f.write(line + "\n")
            logger.warning(
                f"⚠  {len(unmatched)} events skipped "
                f"({len(unmatched) - len(unique_unmatched)} duplicates); "
                f"see {unmatched_p}"
            )

        # ── Summary ───────────────────────────────────────────────────────
        logger.info("=" * 70)
        if count > 0:
            matched_pct = 100 * count / len(events)
            logger.info(f"✓ {count} / {len(events)} events written ({matched_pct:.1f}%)")
            logger.info(f"  Output : {output_path}")
            logger.info(f"  Upload : https://trakt.tv/import")
            logger.info(f"  Tip    : test a 20-row slice first; undo at Settings → Data")
        else:
            logger.error("No rows written. Review log for details.")
            sys.exit(1)
        logger.info("=" * 70)

    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
