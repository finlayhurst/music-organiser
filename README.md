# music-organiser

A personal work-in-progress tool for pulling together listening history from Spotify and Apple Music exports into a local DuckDB database, enriching tracks with audio/pace features, and clustering them into playlists by feel rather than genre.

## Status

Early work in progress. Built as a personal side project while waiting on full Spotify and Apple Music data exports. The local ingestion parsers, DuckDB schema, enrichment scaffolding, and baseline clustering CLI are in place and tested against synthetic fixtures, with active tuning still ahead once real library data is loaded.

## What's in here

- **Ingestion (`src/music_organiser/ingest/`):** Parses Spotify JSON exports and Apple Music CSV play history, separating music plays from podcasts and normalising tracks across services (by ISRC, falling back to artist + title).
- **Storage (`src/music_organiser/db.py`):** Local single-file DuckDB database (`data/library.duckdb`, git-ignored).
- **Enrichment (`src/music_organiser/enrich/`):** Layered audio-feature lookup (public Parquet datasets, ReccoBeats API, and optional local audio embeddings) to work around Spotify's deprecated audio-features endpoint.
- **Clustering & CLI (`src/music_organiser/cluster.py`, `cli.py`):** Typer CLI for ingesting exports, enriching tracks, running pace/feel clustering, and pushing playlists via the Spotify Web API.

See [ARCHITECTURE.md](ARCHITECTURE.md) for stack details and the enrichment pipeline.

## Quick start

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync --extra dev
cp .env.example .env   # add your own Spotify Developer app credentials
uv run pytest
```

Personal exports and databases live under `data/` and are git-ignored.

## Licence

MIT
