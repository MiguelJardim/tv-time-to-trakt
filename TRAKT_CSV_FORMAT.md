# Trakt CSV Import Format — Episode-Level Watch History

## Trakt's Official CSV Spec (from https://trakt.tv/import)

```
Fields
  {id}_id      — trakt_id, imdb_id, tmdb_id, or tvdb_id. Required.
  type         — movie, episode, show, season. Recommended.
  watched_at   — ISO 8601 datetime. Optional.
  watchlisted_at, rating, rated_at — optional.

Example:
  imdb_id,type,watched_at,watchlisted_at,rating,rated_at
  tt0068646,movie,2024-10-25T20:00:00Z,2024-10-01T10:00:00Z,7,2024-10-25T21:00:00Z
  tt15239678,movie,,2024-04-30T11:00:00Z,,
```

## Why You Need type='episode' (Not type='show')

`type='show'` + `watched_at` marks the **entire show** as watched at that one timestamp.
Every episode gets that same date, and each additional row for the same show re-marks
all its episodes — hence the **wrong dates and duplicates** observed during import.

`type='episode'` requires an **episode-level ID** (not the show's TVDB/IMDB ID).
There are no season/episode-number columns in Trakt's CSV format; the ID alone
identifies the exact episode.

### Correct format (this script's output)

```csv
trakt_id,type,watched_at
266940914,episode,2023-10-25T02:30:14Z   ← Legion S01E02
266940920,episode,2023-10-25T02:57:21Z   ← Legion S01E08
266940917,episode,2023-10-24T18:10:35Z   ← Legion S01E05
```

Each row = one real watch event. Rewatches = separate rows with distinct timestamps.

### Old (broken) format

```csv
tvdb_id,type,watched_at
320724,show,2023-10-25T02:30:14Z   ← marks ALL Legion episodes watched at this time
320724,show,2023-10-24T18:10:35Z   ← marks ALL Legion episodes watched AGAIN
```

## How Episode IDs Are Obtained

The script uses two Trakt API calls per show:

1. `GET /search/tvdb/{tvdb_show_id}?type=show`
   → resolves the show's TVDB ID (embedded in TV Time's export as `s_id`) to
     the Trakt show ID. Deterministic — no name ambiguity.

2. `GET /shows/{trakt_show_id}/seasons?extended=episodes`
   → returns every season/episode with `{"trakt": ..., "tvdb": ..., "imdb": ..., "tmdb": ...}`.
   → script builds a `"season:episode" → ids` lookup table.

Both results are cached (`show_id_cache.json`, `episode_id_cache.json`) so
subsequent runs are instant.

## What the Output Looks Like

```
trakt_id,type,watched_at
266940914,episode,2023-10-25T02:30:14Z
266940920,episode,2023-10-25T02:57:21Z
266940917,episode,2023-10-24T18:10:35Z
...
```

~9,303 rows for a typical TV Time export with 130 shows, 2017–2026 date range.

## Tips

- **Test before full import:** upload a 20-row slice to https://trakt.tv/import,
  confirm the preview shows correct show names, episodes, and dates.
- **Undo is available:** Settings → Data → Import History → remove any import.
- **Trakt de-duplicates automatically** — safe to re-import if something goes wrong.
- **Unresolved episodes** (mostly season-0 specials) are listed in `unmatched_episodes.txt`.
