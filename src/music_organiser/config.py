"""Configuration and path management for Music Organiser."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def find_project_root() -> Path:
    """Resolve the project root directory."""
    env_root = os.getenv("MUSIC_ORGANISER_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    # Walk up from this file: src/music_organiser/config.py -> project root
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    project_root: Path
    data_dir: Path
    raw_spotify_dir: Path
    raw_apple_dir: Path
    db_path: Path
    spotify_cache_path: Path
    spotify_client_id: str | None
    spotify_client_secret: str | None
    spotify_redirect_uri: str


def load_settings(project_root: Path | None = None) -> Settings:
    """Load settings from `.env` at the project root without logging secrets."""
    root = (project_root or find_project_root()).resolve()
    env_path = root / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)

    data_dir = root / "data"
    return Settings(
        project_root=root,
        data_dir=data_dir,
        raw_spotify_dir=data_dir / "raw" / "spotify",
        raw_apple_dir=data_dir / "raw" / "apple",
        db_path=data_dir / "library.duckdb",
        spotify_cache_path=root / ".spotify_cache",
        spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID") or None,
        spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET") or None,
        spotify_redirect_uri=os.getenv(
            "SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback"
        ),
    )
