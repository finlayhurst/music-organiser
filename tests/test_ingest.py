"""End-to-end parser tests using realistic mock Spotify and Apple Music exports."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from music_organiser.db import connect_db, strip_mixed_suffix
from music_organiser.ingest import ingest_apple_directory, ingest_spotify_directory


def test_strip_mixed_suffix() -> None:
    title, mixed = strip_mixed_suffix("Bicep - Glue (Mixed)")
    assert title == "Bicep - Glue"
    assert mixed is True

    title2, mixed2 = strip_mixed_suffix("Glue (Original Mix)")
    assert title2 == "Glue (Original Mix)"
    assert mixed2 is False


def test_ingest_spotify_and_apple_unification(tmp_path: Path) -> None:
    db_path = tmp_path / "test.duckdb"
    sp_dir = tmp_path / "spotify"
    ap_dir = tmp_path / "apple"
    sp_dir.mkdir()
    ap_dir.mkdir()

    # 1. Mock Spotify YourLibrary.json
    (sp_dir / "YourLibrary.json").write_text(
        json.dumps(
            {
                "tracks": [
                    {
                        "artist": "Bicep",
                        "album": "Bicep",
                        "track": "Glue",
                        "uri": "spotify:track:2aJDlirz6v2a4HREki98cP",
                    },
                    {
                        "artist": "Four Tet",
                        "album": "Three",
                        "track": "Loved",
                        "uri": "spotify:track:4testFourTetTrackId123",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # 2. Mock Spotify Extended Streaming History (2 music plays + 1 podcast play)
    (sp_dir / "Streaming_History_Audio_2024_0.json").write_text(
        json.dumps(
            [
                {
                    "ts": "2024-06-15T21:14:00Z",
                    "platform": "iOS",
                    "ms_played": 269000,
                    "master_metadata_track_name": "Glue",
                    "master_metadata_album_artist_name": "Bicep",
                    "master_metadata_album_album_name": "Bicep",
                    "spotify_track_uri": "spotify:track:2aJDlirz6v2a4HREki98cP",
                    "episode_name": None,
                    "episode_show_name": None,
                    "spotify_episode_uri": None,
                    "reason_start": "clickrow",
                    "reason_end": "trackdone",
                    "shuffle": False,
                    "skipped": False,
                },
                {
                    "ts": "2024-06-15T22:00:00Z",
                    "platform": "iOS",
                    "ms_played": 1800000,
                    "master_metadata_track_name": None,
                    "master_metadata_album_artist_name": None,
                    "master_metadata_album_album_name": None,
                    "spotify_track_uri": None,
                    "episode_name": "Ep. 42: Sound Design",
                    "episode_show_name": "Electronic Beats Podcast",
                    "spotify_episode_uri": "spotify:episode:7podExample123",
                    "reason_start": "clickrow",
                    "reason_end": "trackdone",
                    "shuffle": False,
                    "skipped": False,
                },
            ]
        ),
        encoding="utf-8",
    )

    # 3. Mock Apple Music Play Activity.csv including a DJ mix play of "Glue (Mixed)"
    apple_csv = ap_dir / "Apple Music Play Activity.csv"
    with apple_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "Song Name",
                "Artist Name",
                "Album Name",
                "Container Name",
                "Container Type",
                "Container Artist Name",
                "Event Start Timestamp",
                "Play Duration Milliseconds",
                "Media Duration In Milliseconds",
                "End Reason Type",
                "Media Type",
            ],
        )
        writer.writeheader()
        # Track inside a DJ mix that matches Spotify's "Bicep - Glue"
        writer.writerow(
            {
                "Song Name": "Glue (Mixed)",
                "Artist Name": "Bicep",
                "Album Name": "Bicep at Printworks (DJ Mix)",
                "Container Name": "Bicep at Printworks (DJ Mix)",
                "Container Type": "ALBUM",
                "Container Artist Name": "Bicep",
                "Event Start Timestamp": "2025-01-10T19:30:00Z",
                "Play Duration Milliseconds": "210000",
                "Media Duration In Milliseconds": "215000",
                "End Reason Type": "NATURAL_END_OF_TRACK",
                "Media Type": "AUDIO",
            }
        )
        # Exclusive Apple track inside a DJ mix (not on Spotify)
        writer.writerow(
            {
                "Song Name": "Unreleased ID (Mixed)",
                "Artist Name": "Overmono",
                "Album Name": "Boiler Room London (DJ Mix)",
                "Container Name": "Boiler Room London (DJ Mix)",
                "Container Type": "ALBUM",
                "Container Artist Name": "Overmono",
                "Event Start Timestamp": "2025-01-10T19:34:00Z",
                "Play Duration Milliseconds": "180000",
                "Media Duration In Milliseconds": "185000",
                "End Reason Type": "NATURAL_END_OF_TRACK",
                "Media Type": "AUDIO",
            }
        )

    con = connect_db(db_path)
    try:
        sp_stats = ingest_spotify_directory(con, sp_dir)
        assert sp_stats.liked_tracks == 2
        assert sp_stats.music_plays == 1
        assert sp_stats.podcast_plays == 1

        ap_stats = ingest_apple_directory(con, ap_dir)
        assert ap_stats.music_plays == 2
        assert ap_stats.dj_mix_plays == 2
        # "Glue (Mixed)" should unify onto Spotify's canonical track_key!
        assert ap_stats.matched_existing_tracks == 1

        # Verify podcasts stayed completely out of `plays`
        total_music_plays = con.execute("SELECT COUNT(*) FROM plays").fetchone()[0]
        total_podcast_plays = con.execute("SELECT COUNT(*) FROM podcast_plays").fetchone()[0]
        assert total_music_plays == 3
        assert total_podcast_plays == 1

        # Verify Glue has plays from both Spotify AND Apple DJ Mix under the SAME track_key
        glue_sources = {
            r[0]
            for r in con.execute(
                "SELECT source FROM plays WHERE track_key = 'sp:2aJDlirz6v2a4HREki98cP'"
            ).fetchall()
        }
        assert glue_sources == {"spotify_extended", "apple_activity"}

        # Idempotency check: re-running ingestion doesn't duplicate plays
        ingest_spotify_directory(con, sp_dir)
        ingest_apple_directory(con, ap_dir)
        assert con.execute("SELECT COUNT(*) FROM plays").fetchone()[0] == 3
        assert con.execute("SELECT COUNT(*) FROM podcast_plays").fetchone()[0] == 1
    finally:
        con.close()
