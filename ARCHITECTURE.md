# Architecture

Technical overview of **music-organiser** (Python 3.12+ with `uv`).

## Stack

| Layer | Choice | Notes |
|---|---|---|
| **Runtime & packaging** | Python 3.12+ & `uv` | Fast virtual environments and lockfile reproducibility. |
| **Local database** | DuckDB (`data/library.duckdb`) | Single local file (git-ignored). Reads Spotify JSON, Apple CSV, and remote Parquet directly with no server or Docker setup. |
| **Spotify API** | `spotipy` (OAuth PKCE) | Reads liked songs and playlists and writes curated playlists back, using `http://127.0.0.1:8888/callback`. |
| **Audio enrichment** | Layered waterfall (below) | Maximises track coverage while keeping API calls low. |
| **Audio ML (optional)** | PyTorch, Hugging Face `transformers` (CLAP, MERT), `librosa` | Local audio embeddings and BPM/onset fallback for tracks missing from external feature tables. |
| **Clustering** | `scikit-learn` | Discovers pace and feel clusters without forcing rigid genre buckets upfront. |

## Audio Feature Enrichment Waterfall

Because Spotify restricted `/v1/audio-features` for new developer apps in late 2024, enrichment layers several sources and caches every lookup locally in DuckDB:

1. **Layer 1 - Public Parquet datasets (fast path):**
   - Queries remote Parquet datasets (`ozefe/spotify_audio_features`, `GD-Studio/embeat_45m_spotify_tracks`) via DuckDB for matching Spotify track IDs without downloading full datasets locally.
2. **Layer 2 - ReccoBeats API (newer and missing tracks):**
   - Batched requests to `https://api.reccobeats.com/v1/audio-features` with rate-limit backoff for recent releases and missing tracks (`tempo`, `energy`, `danceability`, `valence`, `acousticness`, `instrumentalness`, `loudness`).
3. **Layer 3 - Preview audio & local models (underground/DJ tracks):**
   - Optional 30-second preview lookup with local `librosa` BPM/energy extraction and LAION CLAP (`laion/larger_clap_music`) audio-text embeddings for similarity and mood clustering.

## Unified Data Model (`data/library.duckdb`)

- **`tracks`**: Unified track catalogue matched across Spotify and Apple Music (by ISRC where available, falling back to normalised artist + title).
- **`plays`**: Unified music playback history from Spotify (`Streaming_History_Audio_*.json` / `StreamingHistory_music_*.json`) and Apple Music (`Apple Music Play Activity.csv`). Apple DJ-mix plays retain `is_dj_mix`, `container_name`, and `container_artist` while stripping `(Mixed)` suffixes when matching canonical tracks.
- **`podcast_plays`**: Separate table populated from Spotify events where `spotify_episode_uri IS NOT NULL`.
- **`audio_features` & `track_embeddings`**: Cached pace/energy metrics and embeddings.
- **`clusters` & `playlists`**: Proposed groupings, manual overrides, and synced Spotify playlist IDs.
