"""Spotify Web API client for syncing Liked Songs, playlists, and publishing curated playlists."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import duckdb
import spotipy
from spotipy.oauth2 import SpotifyOAuth

from music_organiser.config import Settings
from music_organiser.db import make_track_key, normalize_text, strip_mixed_suffix

SPOTIFY_SCOPES = (
    "user-library-read "
    "playlist-read-private "
    "playlist-read-collaborative "
    "playlist-modify-private "
    "playlist-modify-public"
)


@dataclass
class SpotifySyncStats:
    liked_tracks: int = 0
    playlists: int = 0
    playlist_tracks: int = 0


def create_spotify_client(
    settings: Settings, *, open_browser: bool = True
) -> spotipy.Spotify:
    """Create an authenticated Spotipy client using loopback OAuth."""
    if not settings.spotify_client_id or not settings.spotify_client_secret:
        raise ValueError(
            "SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET must be set in .env"
        )
    auth_manager = SpotifyOAuth(
        client_id=settings.spotify_client_id,
        client_secret=settings.spotify_client_secret,
        redirect_uri=settings.spotify_redirect_uri,
        scope=SPOTIFY_SCOPES,
        cache_path=str(settings.spotify_cache_path),
        open_browser=open_browser,
    )
    return spotipy.Spotify(auth_manager=auth_manager, requests_timeout=20, retries=3)


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def _upsert_spotify_api_track(
    con: duckdb.DuckDBPyConnection,
    track: dict,
    *,
    is_liked: bool = False,
    liked_at: datetime | None = None,
) -> str | None:
    sp_id = track.get("id")
    title = (track.get("name") or "").strip()
    artists = track.get("artists") or []
    artist = ", ".join(a.get("name", "").strip() for a in artists if a.get("name"))
    if not sp_id or not title or not artist:
        return None

    album_obj = track.get("album") or {}
    album = (album_obj.get("name") or "").strip() or None
    release_date = album_obj.get("release_date")
    isrc = (track.get("external_ids") or {}).get("isrc")
    duration_ms = track.get("duration_ms")
    popularity = track.get("popularity")
    uri = track.get("uri") or f"spotify:track:{sp_id}"

    cleaned_title, _ = strip_mixed_suffix(title)
    track_key = make_track_key(spotify_id=sp_id, artist=artist, title=cleaned_title)
    norm_artist = normalize_text(artist)
    norm_title = normalize_text(cleaned_title)

    con.execute(
        """
        INSERT INTO tracks (
            track_key, spotify_id, spotify_uri, isrc, title, artist, album,
            duration_ms, release_date, popularity, is_liked_spotify,
            liked_at_spotify, normalized_artist, normalized_title, source
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'spotify_api')
        ON CONFLICT (track_key) DO UPDATE SET
            spotify_id = COALESCE(excluded.spotify_id, tracks.spotify_id),
            spotify_uri = COALESCE(excluded.spotify_uri, tracks.spotify_uri),
            isrc = COALESCE(excluded.isrc, tracks.isrc),
            album = COALESCE(excluded.album, tracks.album),
            duration_ms = COALESCE(excluded.duration_ms, tracks.duration_ms),
            release_date = COALESCE(excluded.release_date, tracks.release_date),
            popularity = COALESCE(excluded.popularity, tracks.popularity),
            is_liked_spotify = tracks.is_liked_spotify OR excluded.is_liked_spotify,
            liked_at_spotify = COALESCE(tracks.liked_at_spotify, excluded.liked_at_spotify),
            updated_at = now()
        """,
        [
            track_key,
            sp_id,
            uri,
            isrc,
            cleaned_title,
            artist,
            album,
            duration_ms,
            release_date,
            popularity,
            is_liked,
            liked_at,
            norm_artist,
            norm_title,
        ],
    )
    return track_key


def sync_spotify_library(
    con: duckdb.DuckDBPyConnection,
    sp: spotipy.Spotify,
    *,
    include_playlists: bool = True,
    max_liked: int | None = None,
) -> SpotifySyncStats:
    """Sync Liked Songs (and optionally existing playlists) from Spotify Web API."""
    stats = SpotifySyncStats()

    # 1. Sync Liked Songs
    offset = 0
    page_size = 50
    while True:
        batch = sp.current_user_saved_tracks(limit=page_size, offset=offset)
        items = batch.get("items") or []
        if not items:
            break
        for entry in items:
            track = entry.get("track")
            if not track or track.get("is_local"):
                continue
            liked_at = _parse_iso_utc(entry.get("added_at"))
            if _upsert_spotify_api_track(
                con, track, is_liked=True, liked_at=liked_at
            ):
                stats.liked_tracks += 1
            if max_liked is not None and stats.liked_tracks >= max_liked:
                break
        if (
            not batch.get("next")
            or (max_liked is not None and stats.liked_tracks >= max_liked)
        ):
            break
        offset += page_size

    # 2. Sync existing playlists owned/followed by user
    if include_playlists:
        pl_offset = 0
        while True:
            pl_batch = sp.current_user_playlists(limit=50, offset=pl_offset)
            playlists = pl_batch.get("items") or []
            if not playlists:
                break
            for pl in playlists:
                if not pl or not pl.get("id"):
                    continue
                pl_id = f"sp:{pl['id']}"
                total = (pl.get("tracks") or {}).get("total") or 0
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
                    [pl_id, pl.get("name") or "Untitled", pl.get("description"), total],
                )
                stats.playlists += 1

                # Fetch playlist tracks
                tr_offset = 0
                pos = 0
                while True:
                    tr_batch = sp.playlist_items(
                        pl["id"],
                        limit=100,
                        offset=tr_offset,
                        additional_types=("track",),
                    )
                    tr_items = tr_batch.get("items") or []
                    if not tr_items:
                        break
                    for tr_entry in tr_items:
                        track = tr_entry.get("track")
                        if not track or track.get("is_local") or track.get("type") != "track":
                            continue
                        track_key = _upsert_spotify_api_track(con, track, is_liked=False)
                        if track_key:
                            con.execute(
                                """
                                INSERT INTO playlist_tracks (playlist_id, track_key, position)
                                VALUES (?, ?, ?)
                                ON CONFLICT (playlist_id, track_key) DO UPDATE SET
                                    position = excluded.position
                                """,
                                [pl_id, track_key, pos],
                            )
                            pos += 1
                            stats.playlist_tracks += 1
                    if not tr_batch.get("next"):
                        break
                    tr_offset += 100

            if not pl_batch.get("next"):
                break
            pl_offset += 50

    return stats
