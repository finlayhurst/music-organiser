"""CLI entry point for Music Organiser."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from music_organiser.cluster import load_enriched_dataframe, suggest_k_and_cluster
from music_organiser.config import load_settings
from music_organiser.db import connect_db
from music_organiser.enrich import enrich_previews_and_bpm, enrich_reccobeats
from music_organiser.ingest import ingest_apple_directory, ingest_spotify_directory
from music_organiser.spotify_client import create_spotify_client, sync_spotify_library

app = typer.Typer(help="AI-assisted personal music library organiser.")
console = Console()


@app.command("init-db")
def init_db() -> None:
    """Initialise the DuckDB database schema."""
    settings = load_settings()
    con = connect_db(settings.db_path)
    con.close()
    console.print(f"[green]Database ready at[/green] {settings.db_path}")


@app.command("ingest-exports")
def ingest_exports(
    spotify_dir: Optional[Path] = typer.Option(None, help="Override Spotify export folder"),
    apple_dir: Optional[Path] = typer.Option(None, help="Override Apple export folder"),
) -> None:
    """Ingest Spotify and Apple Music data exports into DuckDB."""
    settings = load_settings()
    con = connect_db(settings.db_path)
    try:
        sp_stats = ingest_spotify_directory(con, spotify_dir or settings.raw_spotify_dir)
        ap_stats = ingest_apple_directory(con, apple_dir or settings.raw_apple_dir)
    finally:
        con.close()

    console.print(
        f"[bold]Spotify export:[/bold] {sp_stats.files_processed} files | "
        f"{sp_stats.liked_tracks} liked | {sp_stats.playlists} playlists | "
        f"{sp_stats.music_plays} music plays | {sp_stats.podcast_plays} podcast plays"
    )
    console.print(
        f"[bold]Apple export:[/bold] {ap_stats.files_processed} files | "
        f"{ap_stats.library_tracks} library tracks | {ap_stats.music_plays} plays "
        f"({ap_stats.dj_mix_plays} from DJ mixes, {ap_stats.matched_existing_tracks} matched to existing tracks)"
    )


@app.command("sync-spotify")
def sync_spotify(
    playlists: bool = typer.Option(True, help="Also sync existing Spotify playlists"),
    max_liked: Optional[int] = typer.Option(None, help="Optional cap for quick testing"),
) -> None:
    """Sync Liked Songs and playlists directly from the Spotify Web API."""
    settings = load_settings()
    sp = create_spotify_client(settings)
    con = connect_db(settings.db_path)
    try:
        stats = sync_spotify_library(
            con, sp, include_playlists=playlists, max_liked=max_liked
        )
    finally:
        con.close()
    console.print(
        f"[green]Synced from Spotify API:[/green] {stats.liked_tracks} liked songs, "
        f"{stats.playlists} playlists ({stats.playlist_tracks} playlist entries)."
    )


@app.command("enrich")
def enrich(
    limit: Optional[int] = typer.Option(None, help="Cap number of tracks to enrich"),
    previews: bool = typer.Option(False, help="Also fetch iTunes/Deezer previews & fallback BPM"),
) -> None:
    """Enrich library tracks with tempo, energy, danceability, and mood features."""
    settings = load_settings()
    con = connect_db(settings.db_path)
    try:
        rb = enrich_reccobeats(con, limit=limit)
        console.print(
            f"[bold]ReccoBeats:[/bold] {rb.reccobeats_found}/{rb.candidates} enriched "
            f"({rb.errors} errors)"
        )
        if previews:
            pv = enrich_previews_and_bpm(con, limit=limit or 100)
            console.print(
                f"[bold]iTunes/Deezer:[/bold] {pv.previews_found} previews, "
                f"{pv.deezer_bpm_found} fallback BPMs ({pv.errors} errors)"
            )
    finally:
        con.close()


@app.command("stats")
def stats() -> None:
    """Show a summary of what is currently in library.duckdb."""
    settings = load_settings()
    con = connect_db(settings.db_path)
    try:
        table = Table(title="Music Organiser Library Summary")
        table.add_column("Metric", style="cyan")
        table.add_column("Count", justify="right", style="green")

        queries = [
            ("Total unique tracks", "SELECT COUNT(*) FROM tracks"),
            ("Spotify Liked Songs", "SELECT COUNT(*) FROM tracks WHERE is_liked_spotify"),
            ("Apple Library tracks", "SELECT COUNT(*) FROM tracks WHERE in_apple_library"),
            ("Tracks with audio features", "SELECT COUNT(*) FROM audio_features WHERE tempo IS NOT NULL"),
            ("Tracks with 30s preview URL", "SELECT COUNT(*) FROM audio_features WHERE preview_url IS NOT NULL"),
            ("Music play events", "SELECT COUNT(*) FROM plays"),
            ("  - from Apple DJ mixes", "SELECT COUNT(*) FROM plays WHERE is_dj_mix"),
            ("Podcast play events (separate)", "SELECT COUNT(*) FROM podcast_plays"),
            ("Playlists tracked", "SELECT COUNT(*) FROM playlists"),
        ]
        for label, sql in queries:
            val = con.execute(sql).fetchone()[0]
            table.add_row(label, f"{val:,}")
    finally:
        con.close()
    console.print(table)


@app.command("preview-clusters")
def preview_clusters(
    k: Optional[int] = typer.Option(None, help="Number of clusters (auto-selected if omitted)"),
    all_tracks: bool = typer.Option(False, help="Cluster all enriched tracks instead of Liked Songs only"),
) -> None:
    """Discover natural pace & energy clusters in your enriched library."""
    settings = load_settings()
    con = connect_db(settings.db_path)
    try:
        df = load_enriched_dataframe(con, liked_only=not all_tracks)
    finally:
        con.close()

    clustered, summaries, scores = suggest_k_and_cluster(df, k=k)
    console.print(
        f"[bold]Clustered {len(clustered):,} tracks into {len(summaries)} pace/energy lanes[/bold]"
    )
    score_str = ", ".join(f"k={ck}: {sc:.3f}" for ck, sc in sorted(scores.items()))
    console.print(f"[dim]Silhouette scores: {score_str}[/dim]\n")

    for s in summaries:
        console.print(
            f"[bold cyan]Lane {s.cluster_id + 1}[/bold cyan] ({s.size} tracks) — "
            f"BPM: [bold]{s.avg_tempo:.0f}[/bold] | Energy: [bold]{s.avg_energy:.2f}[/bold] | "
            f"Dance: {s.avg_danceability:.2f} | Mood(Valence): {s.avg_valence:.2f} | "
            f"Acoustic: {s.avg_acousticness:.2f} | Inst: {s.avg_instrumentalness:.2f}"
        )
        for sample in s.sample_tracks[:4]:
            console.print(f"   • {sample}")
        console.print()


if __name__ == "__main__":
    app()
