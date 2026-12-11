"""Layered audio feature enrichment waterfall:
1. ReccoBeats batch API (Spotify-compatible tempo, energy, danceability, valence, etc.)
2. iTunes Search API (30s previews for local M5 CLAP / librosa analysis)
3. Deezer public API (BPM fallback + 30s previews)
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import duckdb
import httpx

RECCOBEATS_BATCH_URL = "https://api.reccobeats.com/v1/audio-features"
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
DEEZER_SEARCH_URL = "https://api.deezer.com/search"
DEEZER_TRACK_URL = "https://api.deezer.com/track/{track_id}"


@dataclass
class EnrichStats:
    candidates: int = 0
    reccobeats_found: int = 0
    deezer_bpm_found: int = 0
    previews_found: int = 0
    errors: int = 0


def _chunked(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _extract_id_from_reccobeats_item(item: dict) -> str | None:
    """ReccoBeats returns `href` with the Spotify track URL and/or `id`."""
    href = item.get("href") or ""
    if "open.spotify.com/track/" in href:
        return href.split("open.spotify.com/track/")[-1].split("?")[0].strip("/")
    return item.get("spotifyId") or item.get("spotify_id") or item.get("id")


def enrich_reccobeats(
    con: duckdb.DuckDBPyConnection,
    *,
    batch_size: int = 40,
    delay_seconds: float = 0.35,
    limit: int | None = None,
) -> EnrichStats:
    """Fetch Spotify-style audio features from ReccoBeats for unenriched tracks."""
    stats = EnrichStats()
    query = """
        SELECT t.track_key, t.spotify_id
        FROM tracks t
        LEFT JOIN audio_features af ON af.track_key = t.track_key
        WHERE t.spotify_id IS NOT NULL
          AND af.tempo IS NULL
        ORDER BY t.is_liked_spotify DESC, t.updated_at DESC
    """
    if limit is not None:
        query += f" LIMIT {int(limit)}"
    rows = con.execute(query).fetchall()
    stats.candidates = len(rows)
    if not rows:
        return stats

    sp_to_key = {sp_id: tk for tk, sp_id in rows}
    sp_ids = [sp_id for _, sp_id in rows]

    with httpx.Client(timeout=20.0, headers={"Accept": "application/json"}) as client:
        for chunk in _chunked(sp_ids, batch_size):
            retries = 0
            while retries < 4:
                try:
                    resp = client.get(
                        RECCOBEATS_BATCH_URL, params={"ids": ",".join(chunk)}
                    )
                    if resp.status_code == 429:
                        wait = float(resp.headers.get("Retry-After", "2"))
                        time.sleep(min(wait, 15.0))
                        retries += 1
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    items = (
                        payload.get("content", [])
                        if isinstance(payload, dict)
                        else payload
                    )
                    for item in items:
                        sp_id = _extract_id_from_reccobeats_item(item)
                        track_key = sp_to_key.get(sp_id) if sp_id else None
                        if not track_key:
                            continue
                        con.execute(
                            """
                            INSERT INTO audio_features (
                                track_key, spotify_id, source,
                                tempo, energy, danceability, valence,
                                acousticness, instrumentalness, liveness,
                                speechiness, loudness, musical_key, mode
                            )
                            VALUES (?, ?, 'reccobeats', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (track_key) DO UPDATE SET
                                tempo = COALESCE(excluded.tempo, audio_features.tempo),
                                energy = COALESCE(excluded.energy, audio_features.energy),
                                danceability = COALESCE(excluded.danceability, audio_features.danceability),
                                valence = COALESCE(excluded.valence, audio_features.valence),
                                acousticness = COALESCE(excluded.acousticness, audio_features.acousticness),
                                instrumentalness = COALESCE(excluded.instrumentalness, audio_features.instrumentalness),
                                liveness = COALESCE(excluded.liveness, audio_features.liveness),
                                speechiness = COALESCE(excluded.speechiness, audio_features.speechiness),
                                loudness = COALESCE(excluded.loudness, audio_features.loudness),
                                musical_key = COALESCE(excluded.musical_key, audio_features.musical_key),
                                mode = COALESCE(excluded.mode, audio_features.mode),
                                fetched_at = now()
                            """,
                            [
                                track_key,
                                sp_id,
                                item.get("tempo"),
                                item.get("energy"),
                                item.get("danceability"),
                                item.get("valence"),
                                item.get("acousticness"),
                                item.get("instrumentalness"),
                                item.get("liveness"),
                                item.get("speechiness"),
                                item.get("loudness"),
                                item.get("key"),
                                item.get("mode"),
                            ],
                        )
                        stats.reccobeats_found += 1
                    break
                except httpx.HTTPError:
                    stats.errors += 1
                    retries += 1
                    time.sleep(1.0 * retries)
            time.sleep(delay_seconds)

    return stats


def enrich_previews_and_bpm(
    con: duckdb.DuckDBPyConnection,
    *,
    limit: int = 50,
    delay_seconds: float = 0.25,
) -> EnrichStats:
    """Fetch 30s preview URLs (iTunes) and BPM fallback (Deezer) for tracks lacking them."""
    stats = EnrichStats()
    rows = con.execute(
        """
        SELECT t.track_key, t.spotify_id, t.artist, t.title, af.tempo, af.preview_url
        FROM tracks t
        LEFT JOIN audio_features af ON af.track_key = t.track_key
        WHERE af.preview_url IS NULL OR af.tempo IS NULL
        ORDER BY t.is_liked_spotify DESC
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    stats.candidates = len(rows)

    with httpx.Client(timeout=15.0) as client:
        for track_key, sp_id, artist, title, existing_tempo, existing_preview in rows:
            preview_url = existing_preview
            preview_source = None
            bpm = existing_tempo

            # 1. iTunes Search for reliable 30s M4A preview
            if not preview_url:
                try:
                    resp = client.get(
                        ITUNES_SEARCH_URL,
                        params={
                            "term": f"{artist} {title}",
                            "media": "music",
                            "entity": "song",
                            "limit": 3,
                        },
                    )
                    if resp.status_code == 200:
                        results = resp.json().get("results") or []
                        for r in results:
                            if r.get("previewUrl"):
                                preview_url = r["previewUrl"]
                                preview_source = "itunes"
                                stats.previews_found += 1
                                break
                except httpx.HTTPError:
                    stats.errors += 1

            # 2. Deezer search for BPM fallback (and preview fallback)
            if bpm is None or not preview_url:
                try:
                    q = f'artist:"{artist.split(",")[0].strip()}" track:"{title}"'
                    resp = client.get(DEEZER_SEARCH_URL, params={"q": q, "limit": 1})
                    if resp.status_code == 200:
                        data = resp.json().get("data") or []
                        if data:
                            dz_track = data[0]
                            if not preview_url and dz_track.get("preview"):
                                preview_url = dz_track["preview"]
                                preview_source = "deezer"
                                stats.previews_found += 1
                            if bpm is None and dz_track.get("id"):
                                detail = client.get(
                                    DEEZER_TRACK_URL.format(track_id=dz_track["id"])
                                )
                                if detail.status_code == 200:
                                    dz_bpm = detail.json().get("bpm")
                                    if dz_bpm and float(dz_bpm) > 0:
                                        bpm = float(dz_bpm)
                                        stats.deezer_bpm_found += 1
                except httpx.HTTPError:
                    stats.errors += 1

            if preview_url or bpm is not None:
                con.execute(
                    """
                    INSERT INTO audio_features (
                        track_key, spotify_id, source, tempo, preview_url, preview_source
                    )
                    VALUES (?, ?, 'deezer', ?, ?, ?)
                    ON CONFLICT (track_key) DO UPDATE SET
                        tempo = COALESCE(audio_features.tempo, excluded.tempo),
                        preview_url = COALESCE(audio_features.preview_url, excluded.preview_url),
                        preview_source = COALESCE(audio_features.preview_source, excluded.preview_source),
                        fetched_at = now()
                    """,
                    [track_key, sp_id, bpm, preview_url, preview_source],
                )
            time.sleep(delay_seconds)

    return stats
