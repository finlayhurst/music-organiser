"""Data-guided pace and feel clustering for enriched music libraries."""

from __future__ import annotations

from dataclasses import dataclass

import duckdb
import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score
from sklearn.preprocessing import StandardScaler

PACE_FEATURE_COLS = [
    "tempo",
    "energy",
    "danceability",
    "valence",
    "acousticness",
    "instrumentalness",
    "loudness",
]

# Slightly emphasise tempo & energy since the user prefers pace-driven playlists
FEATURE_WEIGHTS = {
    "tempo": 1.4,
    "energy": 1.5,
    "danceability": 1.2,
    "valence": 1.0,
    "acousticness": 0.9,
    "instrumentalness": 0.8,
    "loudness": 0.8,
}


@dataclass
class ClusterSummary:
    cluster_id: int
    size: int
    avg_tempo: float
    avg_energy: float
    avg_danceability: float
    avg_valence: float
    avg_acousticness: float
    avg_instrumentalness: float
    sample_tracks: list[str]


def load_enriched_dataframe(
    con: duckdb.DuckDBPyConnection, *, liked_only: bool = True
) -> pd.DataFrame:
    """Load enriched tracks into a DataFrame for clustering."""
    where_clause = "WHERE t.is_liked_spotify AND af.tempo IS NOT NULL" if liked_only else "WHERE af.tempo IS NOT NULL"
    return con.execute(
        f"""
        SELECT
            t.track_key,
            t.spotify_id,
            t.title,
            t.artist,
            t.album,
            t.is_liked_spotify,
            af.tempo,
            af.energy,
            af.danceability,
            af.valence,
            af.acousticness,
            af.instrumentalness,
            af.loudness
        FROM tracks t
        JOIN audio_features af ON af.track_key = t.track_key
        {where_clause}
        """
    ).df()


def suggest_k_and_cluster(
    df: pd.DataFrame, *, k: int | None = None, k_range: tuple[int, int] = (4, 9)
) -> tuple[pd.DataFrame, list[ClusterSummary], dict[int, float]]:
    """Cluster tracks by pace/energy/feel, optionally auto-selecting k via silhouette."""
    clean = df.dropna(subset=PACE_FEATURE_COLS).copy()
    if len(clean) < 10:
        raise ValueError(f"Need at least 10 enriched tracks to cluster, found {len(clean)}.")

    # Clamp extreme half/double-time tempos mildly (50-200 BPM) for stability
    features = clean[PACE_FEATURE_COLS].copy()
    features["tempo"] = features["tempo"].clip(50, 200)

    scaler = StandardScaler()
    X = scaler.fit_transform(features.values)
    weights = np.array([FEATURE_WEIGHTS[c] for c in PACE_FEATURE_COLS])
    X_weighted = X * weights

    scores: dict[int, float] = {}
    min_k, max_k = k_range
    max_k = min(max_k, len(clean) - 1)
    for cand_k in range(min_k, max_k + 1):
        km = KMeans(n_clusters=cand_k, random_state=42, n_init=20)
        labels = km.fit_predict(X_weighted)
        scores[cand_k] = float(silhouette_score(X_weighted, labels))

    chosen_k = k if k is not None else max(scores, key=scores.get)
    final_km = KMeans(n_clusters=chosen_k, random_state=42, n_init=25)
    clean["raw_cluster"] = final_km.fit_predict(X_weighted)

    # Order clusters naturally from lowest pace/energy to highest pace/energy!
    order = (
        clean.groupby("raw_cluster")
        .apply(
            lambda g: g["energy"].mean() * 0.65 + (g["tempo"].mean() / 180.0) * 0.35,
            include_groups=False,
        )
        .sort_values()
        .index.tolist()
    )
    remap = {old: new_idx for new_idx, old in enumerate(order)}
    clean["cluster_id"] = clean["raw_cluster"].map(remap)

    summaries: list[ClusterSummary] = []
    for cid in range(chosen_k):
        sub = clean[clean["cluster_id"] == cid]
        # Pick representative tracks closest to cluster centroid
        sub_idx = sub.index
        centroid = X_weighted[clean.index.get_indexer(sub_idx)].mean(axis=0)
        dists = np.linalg.norm(
            X_weighted[clean.index.get_indexer(sub_idx)] - centroid, axis=1
        )
        top_pos = np.argsort(dists)[:6]
        samples = [
            f"{sub.iloc[i]['artist']} — {sub.iloc[i]['title']} ({sub.iloc[i]['tempo']:.0f} BPM, E={sub.iloc[i]['energy']:.2f})"
            for i in top_pos
        ]
        summaries.append(
            ClusterSummary(
                cluster_id=cid,
                size=len(sub),
                avg_tempo=float(sub["tempo"].mean()),
                avg_energy=float(sub["energy"].mean()),
                avg_danceability=float(sub["danceability"].mean()),
                avg_valence=float(sub["valence"].mean()),
                avg_acousticness=float(sub["acousticness"].mean()),
                avg_instrumentalness=float(sub["instrumentalness"].mean()),
                sample_tracks=samples,
            )
        )

    return clean, summaries, scores
