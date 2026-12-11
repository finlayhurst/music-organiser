"""DuckDB schema and database helpers for the unified music library."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import duckdb

SCHEMA_SQL = """
-- Canonical unified tracks table across Spotify & Apple Music
CREATE TABLE IF NOT EXISTS tracks (
    track_key VARCHAR PRIMARY KEY,          -- Canonical key: 'sp:<id>' or 'norm:<artist>|<title>'
    spotify_id VARCHAR,
    spotify_uri VARCHAR,
    isrc VARCHAR,
    title VARCHAR NOT NULL,
    artist VARCHAR NOT NULL,
    album VARCHAR,
    duration_ms INTEGER,
    release_date VARCHAR,
    popularity INTEGER,
    is_liked_spotify BOOLEAN DEFAULT FALSE,
    liked_at_spotify TIMESTAMP,
    in_apple_library BOOLEAN DEFAULT FALSE,
    normalized_artist VARCHAR NOT NULL,
    normalized_title VARCHAR NOT NULL,
    source VARCHAR NOT NULL,                -- 'spotify_api', 'spotify_export', 'apple_export'
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tracks_spotify_id ON tracks(spotify_id);
CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks(isrc);
CREATE INDEX IF NOT EXISTS idx_tracks_norm ON tracks(normalized_artist, normalized_title);

-- Unified music playback events (Spotify + Apple Music, podcasts excluded)
CREATE TABLE IF NOT EXISTS plays (
    play_id VARCHAR PRIMARY KEY,            -- Deterministic hash for idempotent re-imports
    source VARCHAR NOT NULL,                -- 'spotify_extended', 'spotify_account', 'apple_activity'
    played_at TIMESTAMP NOT NULL,           -- UTC timestamp
    track_key VARCHAR,
    spotify_uri VARCHAR,
    title VARCHAR NOT NULL,
    artist VARCHAR NOT NULL,
    album VARCHAR,
    ms_played INTEGER,
    media_duration_ms INTEGER,
    skipped BOOLEAN,
    shuffle BOOLEAN,
    reason_start VARCHAR,
    reason_end VARCHAR,
    platform VARCHAR,
    -- DJ mix / container context (primarily Apple Music)
    is_dj_mix BOOLEAN DEFAULT FALSE,
    container_name VARCHAR,
    container_type VARCHAR,
    container_artist VARCHAR,
    raw_title VARCHAR
);

CREATE INDEX IF NOT EXISTS idx_plays_played_at ON plays(played_at);
CREATE INDEX IF NOT EXISTS idx_plays_track_key ON plays(track_key);
CREATE INDEX IF NOT EXISTS idx_plays_source ON plays(source);

-- Podcasts stored completely separately from music
CREATE TABLE IF NOT EXISTS podcast_plays (
    play_id VARCHAR PRIMARY KEY,
    source VARCHAR NOT NULL,
    played_at TIMESTAMP NOT NULL,
    episode_name VARCHAR,
    show_name VARCHAR,
    spotify_episode_uri VARCHAR,
    ms_played INTEGER,
    skipped BOOLEAN,
    reason_start VARCHAR,
    reason_end VARCHAR,
    platform VARCHAR
);

CREATE INDEX IF NOT EXISTS idx_podcast_plays_show ON podcast_plays(show_name);

-- Cached audio features & enrichment (never re-fetched once cached)
CREATE TABLE IF NOT EXISTS audio_features (
    track_key VARCHAR PRIMARY KEY,
    spotify_id VARCHAR,
    source VARCHAR NOT NULL,                -- 'hf_parquet', 'reccobeats', 'deezer', 'local_librosa', 'merged'
    tempo DOUBLE,
    energy DOUBLE,
    danceability DOUBLE,
    valence DOUBLE,
    acousticness DOUBLE,
    instrumentalness DOUBLE,
    liveness DOUBLE,
    speechiness DOUBLE,
    loudness DOUBLE,
    musical_key INTEGER,
    mode INTEGER,
    time_signature INTEGER,
    genres VARCHAR,                         -- Comma-separated micro-genres (e.g. Every Noise / Discogs)
    preview_url VARCHAR,
    preview_source VARCHAR,                 -- 'itunes', 'deezer'
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Existing & generated playlists
CREATE TABLE IF NOT EXISTS playlists (
    playlist_id VARCHAR PRIMARY KEY,
    name VARCHAR NOT NULL,
    description VARCHAR,
    source VARCHAR NOT NULL,                -- 'spotify_existing', 'apple_existing', 'generated'
    track_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id VARCHAR NOT NULL,
    track_key VARCHAR NOT NULL,
    position INTEGER,
    PRIMARY KEY (playlist_id, track_key)
);
"""

# Patterns commonly appended to tracks inside Apple Music DJ mixes
_MIXED_SUFFIX_RE = re.compile(
    r"\s*[\(\[]\s*(?:mixed|continuous\s+mix|dj\s+mix)\s*[\)\]]\s*$",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")


def strip_mixed_suffix(title: str) -> tuple[str, bool]:
    """Strip '(Mixed)' / '[Mixed]' suffixes from DJ-set tracks.

    Returns (cleaned_title, had_mixed_tag).
    """
    cleaned = _MIXED_SUFFIX_RE.sub("", title).strip()
    return cleaned, cleaned != title.strip()


def normalize_text(text: str) -> str:
    """Normalize artist or track text for cross-platform matching."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip()
    # Normalize common featuring markers
    text = re.sub(r"\b(feat\.?|ft\.?|featuring)\b.*$", "", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def make_track_key(
    *,
    spotify_id: str | None = None,
    artist: str = "",
    title: str = "",
) -> str:
    """Create a deterministic canonical track key."""
    if spotify_id:
        return f"sp:{spotify_id}"
    cleaned_title, _ = strip_mixed_suffix(title)
    return f"norm:{normalize_text(artist)}|{normalize_text(cleaned_title)}"


def extract_spotify_id(uri_or_id: str | None) -> str | None:
    """Extract a bare 22-char Spotify track ID from a URI, URL, or ID."""
    if not uri_or_id:
        return None
    s = uri_or_id.strip()
    if s.startswith("spotify:track:"):
        return s.split(":")[-1]
    if "open.spotify.com/track/" in s:
        return s.split("open.spotify.com/track/")[-1].split("?")[0].strip("/")
    if ":" not in s and "/" not in s:
        return s
    return None


def connect_db(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open DuckDB database and ensure schema exists."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path))
    con.execute(SCHEMA_SQL)
    return con
