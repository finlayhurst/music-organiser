"""Ingest Apple Media Services privacy exports into DuckDB.

Handles `Apple Music Play Activity.csv` and `Apple Music Library Tracks.json`,
including detecting individual tracks played inside Apple Music DJ mixes
(via '(Mixed)' suffixes or DJ mix container metadata) and matching them back
to canonical tracks.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from music_organiser.db import make_track_key, normalize_text, strip_mixed_suffix

_DJ_MIX_CONTAINER_RE = re.compile(
    r"\b(dj\s*mix|essential\s*mix|boiler\s*room|resident\s*advisor|fabric\s*presents|live\s*at|mixmag|cercle|apple\s*music\s*dj\s*mix)\b",
    re.IGNORECASE,
)

_SKIP_END_REASONS = {
    "MANUALLY_SELECTED_PLAYBACK_OF_A_DIFF_ITEM",
    "TRACK_SKIPPED_FORWARDS",
    "TRACK_SKIPPED_BACKWARDS",
    "SCRUB_BEGIN",
}


@dataclass
class AppleIngestStats:
    library_tracks: int = 0
    music_plays: int = 0
    dj_mix_plays: int = 0
    matched_existing_tracks: int = 0
    files_processed: int = 0


def _make_play_id(*parts: object) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_apple_ts(ts_str: str | None) -> datetime | None:
    if not ts_str or not ts_str.strip():
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_int(val: str | int | float | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return None


def _resolve_or_upsert_apple_track(
    con: duckdb.DuckDBPyConnection,
    *,
    artist: str,
    title: str,
    album: str | None,
    duration_ms: int | None = None,
    in_apple_library: bool = False,
) -> tuple[str, bool]:
    """Match against an existing Spotify track by normalized artist+title if possible."""
    cleaned_title, _ = strip_mixed_suffix(title)
    norm_artist = normalize_text(artist)
    norm_title = normalize_text(cleaned_title)

    # First check if a canonical track (e.g. from Spotify) already exists with same artist+title
    row = con.execute(
        """
        SELECT track_key FROM tracks
        WHERE normalized_artist = ? AND normalized_title = ?
        ORDER BY CASE WHEN spotify_id IS NOT NULL THEN 0 ELSE 1 END
        LIMIT 1
        """,
        [norm_artist, norm_title],
    ).fetchone()

    if row:
        existing_key = row[0]
        if in_apple_library:
            con.execute(
                """
                UPDATE tracks
                SET in_apple_library = TRUE,
                    duration_ms = COALESCE(duration_ms, ?),
                    updated_at = now()
                WHERE track_key = ?
                """,
                [duration_ms, existing_key],
            )
        return existing_key, True

    track_key = make_track_key(spotify_id=None, artist=artist, title=cleaned_title)
    con.execute(
        """
        INSERT INTO tracks (
            track_key, title, artist, album, duration_ms,
            in_apple_library, normalized_artist, normalized_title, source
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'apple_export')
        ON CONFLICT (track_key) DO UPDATE SET
            in_apple_library = tracks.in_apple_library OR excluded.in_apple_library,
            duration_ms = COALESCE(tracks.duration_ms, excluded.duration_ms),
            album = COALESCE(tracks.album, excluded.album),
            updated_at = now()
        """,
        [
            track_key,
            cleaned_title,
            artist,
            album,
            duration_ms,
            in_apple_library,
            norm_artist,
            norm_title,
        ],
    )
    return track_key, False


def _detect_dj_mix(
    *,
    raw_title: str,
    had_mixed_tag: bool,
    container_name: str | None,
    album_name: str | None,
) -> bool:
    if had_mixed_tag:
        return True
    for candidate in (container_name or "", album_name or ""):
        if "(DJ Mix)" in candidate or _DJ_MIX_CONTAINER_RE.search(candidate):
            return True
    return False


def ingest_apple_play_activity_csv(
    con: duckdb.DuckDBPyConnection, path: Path
) -> tuple[int, int, int]:
    """Ingest `Apple Music Play Activity.csv`."""
    plays = 0
    dj_mix_plays = 0
    matched_existing = 0

    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            raw_title = (row.get("Song Name") or row.get("Content Name") or "").strip()
            artist = (row.get("Artist Name") or "").strip()
            if not raw_title or not artist:
                continue

            # Skip non-audio items like music videos if explicitly marked
            media_type = (row.get("Media Type") or row.get("Content Specific Type") or "").upper()
            if "VIDEO" in media_type:
                continue

            played_at = _parse_apple_ts(
                row.get("Event Start Timestamp") or row.get("Event End Timestamp")
            )
            if played_at is None:
                continue

            album = (row.get("Album Name") or "").strip() or None
            container_name = (row.get("Container Name") or "").strip() or None
            container_type = (row.get("Container Type") or "").strip() or None
            container_artist = (row.get("Container Artist Name") or "").strip() or None

            cleaned_title, had_mixed_tag = strip_mixed_suffix(raw_title)
            is_dj_mix = _detect_dj_mix(
                raw_title=raw_title,
                had_mixed_tag=had_mixed_tag,
                container_name=container_name,
                album_name=album,
            )

            ms_played = _safe_int(row.get("Play Duration Milliseconds")) or 0
            media_duration_ms = _safe_int(row.get("Media Duration In Milliseconds"))
            end_reason = (row.get("End Reason Type") or "").strip() or None

            skipped: bool | None = None
            if end_reason:
                skipped = end_reason in _SKIP_END_REASONS
            elif media_duration_ms and media_duration_ms > 0:
                skipped = ms_played < min(30_000, int(media_duration_ms * 0.5))

            track_key, matched = _resolve_or_upsert_apple_track(
                con,
                artist=artist,
                title=cleaned_title,
                album=album,
                duration_ms=media_duration_ms,
                in_apple_library=False,
            )
            if matched:
                matched_existing += 1

            play_id = _make_play_id(
                "apple_act",
                played_at.isoformat(),
                artist,
                raw_title,
                ms_played,
            )
            con.execute(
                """
                INSERT INTO plays (
                    play_id, source, played_at, track_key, title, artist, album,
                    ms_played, media_duration_ms, skipped, reason_end, platform,
                    is_dj_mix, container_name, container_type, container_artist,
                    raw_title
                )
                VALUES (?, 'apple_activity', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (play_id) DO NOTHING
                """,
                [
                    play_id,
                    played_at.replace(tzinfo=None),
                    track_key,
                    cleaned_title,
                    artist,
                    album,
                    ms_played,
                    media_duration_ms,
                    skipped,
                    end_reason,
                    (row.get("Device Identifier") or row.get("Client Platform") or "").strip() or None,
                    is_dj_mix,
                    container_name,
                    container_type,
                    container_artist,
                    raw_title,
                ],
            )
            plays += 1
            if is_dj_mix:
                dj_mix_plays += 1

    return plays, dj_mix_plays, matched_existing


def ingest_apple_library_tracks_json(
    con: duckdb.DuckDBPyConnection, path: Path
) -> tuple[int, int]:
    """Ingest `Apple Music Library Tracks.json`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        return 0, 0

    count = 0
    matched_existing = 0
    for item in data:
        title = (item.get("Title") or "").strip()
        artist = (item.get("Artist") or "").strip()
        if not title or not artist:
            continue
        album = (item.get("Album") or "").strip() or None
        duration_ms = _safe_int(item.get("Track Duration"))
        _, matched = _resolve_or_upsert_apple_track(
            con,
            artist=artist,
            title=title,
            album=album,
            duration_ms=duration_ms,
            in_apple_library=True,
        )
        count += 1
        if matched:
            matched_existing += 1
    return count, matched_existing


def ingest_apple_directory(
    con: duckdb.DuckDBPyConnection, apple_dir: Path
) -> AppleIngestStats:
    """Recursively discover and ingest Apple Music export files in a directory."""
    stats = AppleIngestStats()
    if not apple_dir.exists():
        return stats

    for path in sorted(apple_dir.rglob("*")):
        if not path.is_file():
            continue
        lower = path.name.lower()
        if lower == "apple music play activity.csv":
            plays, dj_plays, matched = ingest_apple_play_activity_csv(con, path)
            stats.music_plays += plays
            stats.dj_mix_plays += dj_plays
            stats.matched_existing_tracks += matched
            stats.files_processed += 1
        elif lower == "apple music library tracks.json":
            tracks, matched = ingest_apple_library_tracks_json(con, path)
            stats.library_tracks += tracks
            stats.matched_existing_tracks += matched
            stats.files_processed += 1

    return stats
