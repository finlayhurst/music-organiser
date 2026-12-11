"""Ingest Spotify Account Data and Extended Streaming History exports into DuckDB."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb

from music_organiser.db import (
    extract_spotify_id,
    make_track_key,
    normalize_text,
    strip_mixed_suffix,
)


@dataclass
class SpotifyIngestStats:
    liked_tracks: int = 0
    playlists: int = 0
    playlist_tracks: int = 0
    music_plays: int = 0
    podcast_plays: int = 0
    files_processed: int = 0


def _make_play_id(*parts: object) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_spotify_ts(ts_str: str) -> datetime:
    """Parse both ISO-8601 ('2026-03-04T14:22:05Z') and Account Data ('2026-03-04 14:22')."""
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M")
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _upsert_track(
    con: duckdb.DuckDBPyConnection,
    *,
    spotify_uri: str | None,
    title: str,
    artist: str,
    album: str | None,
    is_liked: bool = False,
    source: str = "spotify_export",
) -> str:
    sp_id = extract_spotify_id(spotify_uri)
    cleaned_title, _ = strip_mixed_suffix(title)
    track_key = make_track_key(spotify_id=sp_id, artist=artist, title=cleaned_title)
    norm_artist = normalize_text(artist)
    norm_title = normalize_text(cleaned_title)

    con.execute(
        """
        INSERT INTO tracks (
            track_key, spotify_id, spotify_uri, title, artist, album,
            is_liked_spotify, normalized_artist, normalized_title, source
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (track_key) DO UPDATE SET
            spotify_id = COALESCE(tracks.spotify_id, excluded.spotify_id),
            spotify_uri = COALESCE(tracks.spotify_uri, excluded.spotify_uri),
            album = COALESCE(tracks.album, excluded.album),
            is_liked_spotify = tracks.is_liked_spotify OR excluded.is_liked_spotify,
            updated_at = now()
        """,
        [
            track_key,
            sp_id,
            spotify_uri,
            cleaned_title,
            artist,
            album,
            is_liked,
            norm_artist,
            norm_title,
            source,
        ],
    )
    return track_key


def ingest_your_library(con: duckdb.DuckDBPyConnection, path: Path) -> int:
    """Ingest Spotify Account Data `YourLibrary.json`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    tracks = data.get("tracks", [])
    count = 0
    for item in tracks:
        title = item.get("track") or ""
        artist = item.get("artist") or ""
        if not title or not artist:
            continue
        _upsert_track(
            con,
            spotify_uri=item.get("uri"),
            title=title,
            artist=artist,
            album=item.get("album"),
            is_liked=True,
            source="spotify_export",
        )
        count += 1
    return count


def ingest_playlists_json(con: duckdb.DuckDBPyConnection, path: Path) -> tuple[int, int]:
    """Ingest Spotify Account Data `Playlist*.json`."""
    data = json.loads(path.read_text(encoding="utf-8"))
    playlists = data.get("playlists", [])
    pl_count = 0
    pt_count = 0
    for idx, pl in enumerate(playlists):
        name = pl.get("name") or f"Untitled Playlist {idx + 1}"
        description = pl.get("description")
        pl_id = f"sp_export:{_make_play_id(name, pl.get('lastModifiedDate', ''))[:12]}"
        items = pl.get("items", [])

        con.execute(
            """
            INSERT INTO playlists (playlist_id, name, description, source, track_count)
            VALUES (?, ?, ?, 'spotify_existing', ?)
            ON CONFLICT (playlist_id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                track_count = excluded.track_count,
                updated_at = now()
            """,
            [pl_id, name, description, len(items)],
        )
        pl_count += 1

        for pos, entry in enumerate(items):
            track_obj = entry.get("track")
            if not track_obj:
                continue
            title = track_obj.get("trackName") or ""
            artist = track_obj.get("artistName") or ""
            if not title or not artist:
                continue
            track_key = _upsert_track(
                con,
                spotify_uri=track_obj.get("trackUri"),
                title=title,
                artist=artist,
                album=track_obj.get("albumName"),
                is_liked=False,
                source="spotify_export",
            )
            con.execute(
                """
                INSERT INTO playlist_tracks (playlist_id, track_key, position)
                VALUES (?, ?, ?)
                ON CONFLICT (playlist_id, track_key) DO UPDATE SET
                    position = excluded.position
                """,
                [pl_id, track_key, pos],
            )
            pt_count += 1
    return pl_count, pt_count


def ingest_extended_streaming_history(
    con: duckdb.DuckDBPyConnection, path: Path
) -> tuple[int, int]:
    """Ingest `Streaming_History_Audio_*.json` (separating music and podcasts)."""
    events = json.loads(path.read_text(encoding="utf-8"))
    music_count = 0
    podcast_count = 0

    for ev in events:
        ts_raw = ev.get("ts")
        if not ts_raw:
            continue
        played_at = _parse_spotify_ts(ts_raw)
        ms_played = int(ev.get("ms_played") or 0)
        platform = ev.get("platform")
        skipped = ev.get("skipped")
        reason_start = ev.get("reason_start")
        reason_end = ev.get("reason_end")

        episode_uri = ev.get("spotify_episode_uri")
        episode_name = ev.get("episode_name")
        show_name = ev.get("episode_show_name")

        # Separate podcasts cleanly from music
        if episode_uri or episode_name or show_name:
            play_id = _make_play_id(
                "sp_ext_pod", ts_raw, episode_uri or episode_name, ms_played
            )
            con.execute(
                """
                INSERT INTO podcast_plays (
                    play_id, source, played_at, episode_name, show_name,
                    spotify_episode_uri, ms_played, skipped, reason_start,
                    reason_end, platform
                )
                VALUES (?, 'spotify_extended', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (play_id) DO NOTHING
                """,
                [
                    play_id,
                    played_at.replace(tzinfo=None),
                    episode_name,
                    show_name,
                    episode_uri,
                    ms_played,
                    skipped,
                    reason_start,
                    reason_end,
                    platform,
                ],
            )
            podcast_count += 1
            continue

        title = ev.get("master_metadata_track_name")
        artist = ev.get("master_metadata_album_artist_name")
        album = ev.get("master_metadata_album_album_name")
        track_uri = ev.get("spotify_track_uri")
        if not title or not artist:
            continue

        track_key = _upsert_track(
            con,
            spotify_uri=track_uri,
            title=title,
            artist=artist,
            album=album,
            is_liked=False,
            source="spotify_export",
        )
        play_id = _make_play_id("sp_ext_mus", ts_raw, track_uri or title, ms_played)
        con.execute(
            """
            INSERT INTO plays (
                play_id, source, played_at, track_key, spotify_uri,
                title, artist, album, ms_played, skipped, shuffle,
                reason_start, reason_end, platform, is_dj_mix, raw_title
            )
            VALUES (?, 'spotify_extended', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE, ?)
            ON CONFLICT (play_id) DO NOTHING
            """,
            [
                play_id,
                played_at.replace(tzinfo=None),
                track_key,
                track_uri,
                title,
                artist,
                album,
                ms_played,
                skipped,
                ev.get("shuffle"),
                reason_start,
                reason_end,
                platform,
                title,
            ],
        )
        music_count += 1

    return music_count, podcast_count


def ingest_account_streaming_history(
    con: duckdb.DuckDBPyConnection, path: Path, *, is_podcast: bool = False
) -> tuple[int, int]:
    """Ingest Account Data `StreamingHistory_music_*.json` / `StreamingHistory_podcast_*.json`."""
    events = json.loads(path.read_text(encoding="utf-8"))
    music_count = 0
    podcast_count = 0

    for ev in events:
        ts_raw = ev.get("endTime")
        if not ts_raw:
            continue
        played_at = _parse_spotify_ts(ts_raw)
        ms_played = int(ev.get("msPlayed") or 0)

        if is_podcast or "podcastName" in ev or "episodeName" in ev:
            show_name = ev.get("podcastName")
            episode_name = ev.get("episodeName")
            play_id = _make_play_id("sp_acc_pod", ts_raw, show_name, episode_name, ms_played)
            con.execute(
                """
                INSERT INTO podcast_plays (
                    play_id, source, played_at, episode_name, show_name, ms_played
                )
                VALUES (?, 'spotify_account', ?, ?, ?, ?)
                ON CONFLICT (play_id) DO NOTHING
                """,
                [
                    play_id,
                    played_at.replace(tzinfo=None),
                    episode_name,
                    show_name,
                    ms_played,
                ],
            )
            podcast_count += 1
            continue

        title = ev.get("trackName")
        artist = ev.get("artistName")
        if not title or not artist:
            continue

        track_key = _upsert_track(
            con,
            spotify_uri=None,
            title=title,
            artist=artist,
            album=None,
            is_liked=False,
            source="spotify_export",
        )
        play_id = _make_play_id("sp_acc_mus", ts_raw, artist, title, ms_played)
        con.execute(
            """
            INSERT INTO plays (
                play_id, source, played_at, track_key, title, artist,
                ms_played, is_dj_mix, raw_title
            )
            VALUES (?, 'spotify_account', ?, ?, ?, ?, ?, FALSE, ?)
            ON CONFLICT (play_id) DO NOTHING
            """,
            [
                play_id,
                played_at.replace(tzinfo=None),
                track_key,
                title,
                artist,
                ms_played,
                title,
            ],
        )
        music_count += 1

    return music_count, podcast_count


def ingest_spotify_directory(
    con: duckdb.DuckDBPyConnection, spotify_dir: Path
) -> SpotifyIngestStats:
    """Recursively discover and ingest all Spotify export files in a directory."""
    stats = SpotifyIngestStats()
    if not spotify_dir.exists():
        return stats

    json_files = sorted(spotify_dir.rglob("*.json"))
    has_extended = any(
        f.name.startswith("Streaming_History_Audio_") for f in json_files
    )

    for path in json_files:
        name = path.name
        if name == "YourLibrary.json":
            stats.liked_tracks += ingest_your_library(con, path)
            stats.files_processed += 1
        elif name.startswith("Playlist") and name.endswith(".json"):
            pls, pts = ingest_playlists_json(con, path)
            stats.playlists += pls
            stats.playlist_tracks += pts
            stats.files_processed += 1
        elif name.startswith("Streaming_History_Audio_"):
            m, p = ingest_extended_streaming_history(con, path)
            stats.music_plays += m
            stats.podcast_plays += p
            stats.files_processed += 1
        elif name.startswith("StreamingHistory_music_") and not has_extended:
            # Only use 1-year account history if full extended history isn't present
            m, p = ingest_account_streaming_history(con, path, is_podcast=False)
            stats.music_plays += m
            stats.podcast_plays += p
            stats.files_processed += 1
        elif name.startswith("StreamingHistory_podcast_") and not has_extended:
            m, p = ingest_account_streaming_history(con, path, is_podcast=True)
            stats.music_plays += m
            stats.podcast_plays += p
            stats.files_processed += 1

    return stats
