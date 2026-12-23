"""Batch float32 K-Means++, sampled blocked silhouette and <10ms snapshot readers for BSH communities."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

SNAPSHOT_KEY_CLUSTERS = "clusters_v2"
BPM_BINS = np.array([0, 82, 98, 112, 126, 140, 160, 1000], dtype=np.float32)

CLUSTER_ARCHETYPES: tuple[tuple[str, str, str], ...] = (
    ("Sintetico", "Electronica / Experimental", "Tus gustos se inclinan hacia sonoridades electronicas y vanguardistas."),
    ("Nocturno", "Post-Punk / Darkwave", "Frecuencias densas, lineas graves profundas y texturas hipnoticas."),
    ("Organico", "Indie / Alternativo", "Predominio de bandas locales, timbres calidos y dinamica viva."),
    ("Cinetico", "Club / Ritmo Alto", "Pulsos rapidos, alta densidad ritmica y energia sostenida."),
    ("Etereo", "Ambient / Downtempo", "Espacios amplios, tempos pausados y envolventes atmosfericas."),
    ("Solar", " Psicodelia / Groove", "Armonias luminosas, medios ricos y cadencia sincopada."),
    (" Subterraneo", "Industrial / Bass", "Subgraves marcados, contraste extremo y percusion seca."),
    ("Prismatico", "Eclectico / Fusion", "Cruces abiertos entre escenas independientes y nodos diversos."),
)


@dataclass
class TasteMatrix:
    """Float32 taste embedding matrix with user and track weight lookup maps."""

    user_ids: list[str]
    matrix: np.ndarray
    track_weights: dict[str, dict[str, float]]


def _l2_float32(block: np.ndarray) -> np.ndarray:
    """Row-wise L2 normalization in float32 without zero-division."""
    arr = block.astype(np.float32, copy=False)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return arr / norms


def kmeans(
    x: np.ndarray,
    k: int,
    seed: int = 7,
    iterations: int = 80,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Float32 K-Means++ clustering using dot-product distance to avoid 3D memory allocation."""
    data = x.astype(np.float32, copy=False)
    n = len(data)
    rng = np.random.default_rng(seed)
    x_norm2 = np.sum(data * data, axis=1, keepdims=True)

    centroids = np.empty((k, data.shape[1]), dtype=np.float32)
    centroids[0] = data[rng.integers(n)]
    min_d2 = np.full(n, np.inf, dtype=np.float32)

    for idx in range(1, k):
        c_prev = centroids[idx - 1: idx]
        d2_new = np.maximum(0.0, x_norm2[:, 0] + float(np.sum(c_prev * c_prev)) - 2.0 * (data @ c_prev.T)[:, 0])
        min_d2 = np.minimum(min_d2, d2_new)
        total = float(min_d2.sum())
        probs = (min_d2 / total) if total > 0 else np.full(n, 1.0 / n, dtype=np.float32)
        centroids[idx] = data[rng.choice(n, p=probs)]

    labels = np.zeros(n, dtype=np.int32)
    for step in range(iterations):
        c_norm2 = np.sum(centroids * centroids, axis=1)[None, :]
        dist2 = np.maximum(0.0, x_norm2 + c_norm2 - 2.0 * (data @ centroids.T))
        new_labels = dist2.argmin(axis=1).astype(np.int32)
        for j in range(k):
            members = data[new_labels == j]
            if len(members):
                centroids[j] = members.mean(axis=0)
        if step > 0 and np.array_equal(new_labels, labels):
            break
        labels = new_labels

    inertia = float(np.sum((data - centroids[labels]) ** 2))
    return labels, centroids, inertia


def silhouette(
    x: np.ndarray,
    labels: np.ndarray,
    max_sample: int = 512,
    block_size: int = 128,
    seed: int = 11,
) -> float | None:
    """Memory-bounded float32 silhouette score over a stratified sample using 2D dot-product blocks."""
    unique_labels = np.unique(labels)
    n = len(x)
    if len(unique_labels) < 2 or n < 3:
        return None

    data = x.astype(np.float32, copy=False)
    if n > max_sample:
        rng = np.random.default_rng(seed)
        idx = rng.choice(n, size=max_sample, replace=False)
        data = data[idx]
        sub_labels = labels[idx]
    else:
        sub_labels = labels

    m = len(data)
    if len(np.unique(sub_labels)) < 2:
        return None

    sq = np.sum(data * data, axis=1)
    scores = np.zeros(m, dtype=np.float32)
    present_labels = np.unique(sub_labels)

    for start in range(0, m, block_size):
        end = min(m, start + block_size)
        chunk = data[start:end]
        d2 = np.maximum(0.0, sq[start:end, None] + sq[None, :] - 2.0 * (chunk @ data.T))
        dists = np.sqrt(d2, dtype=np.float32)

        for local_i in range(end - start):
            global_i = start + local_i
            my_lbl = sub_labels[global_i]
            same_mask = sub_labels == my_lbl
            same_mask[global_i] = False
            if not np.any(same_mask):
                scores[global_i] = 0.0
                continue
            a_val = float(dists[local_i, same_mask].mean())
            b_val = min(
                float(dists[local_i, sub_labels == other_lbl].mean())
                for other_lbl in present_labels
                if other_lbl != my_lbl
            )
            denom = max(a_val, b_val)
            scores[global_i] = (b_val - a_val) / denom if denom > 0 else 0.0

    return round(float(scores.mean()), 4)


def build_taste_matrix(db: Session) -> TasteMatrix:
    """Build float32 user taste embeddings from pre-aggregated UserTrackStat, uploads, BPM and palettes."""
    from sqlalchemy import select

    from app.models import AudioBlob, CatalogEntry, GroupMember, UserTrackStat

    stat_rows = db.execute(
        select(
            UserTrackStat.user_id,
            UserTrackStat.plays,
            CatalogEntry.id,
            CatalogEntry.artist,
            CatalogEntry.palette_id,
            AudioBlob.bpm,
        )
        .join(CatalogEntry, CatalogEntry.id == UserTrackStat.catalog_entry_id)
        .outerjoin(AudioBlob, AudioBlob.id == CatalogEntry.blob_id)
    ).all()

    owner_rows = db.execute(
        select(
            CatalogEntry.owner_user_id,
            CatalogEntry.id,
            CatalogEntry.artist,
            CatalogEntry.palette_id,
            AudioBlob.bpm,
        )
        .outerjoin(AudioBlob, AudioBlob.id == CatalogEntry.blob_id)
        .where(CatalogEntry.owner_user_id.is_not(None))
    ).all()

    track_weights: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    track_meta: dict[str, tuple[str, int, float | None]] = {}

    for user_id, plays, entry_id, artist, palette_id, bpm in stat_rows:
        track_weights[user_id][entry_id] += float(max(1, plays))
        track_meta[entry_id] = ((artist or "").strip().lower(), int(palette_id or 0) % 64, bpm)

    for owner_id, entry_id, artist, palette_id, bpm in owner_rows:
        if owner_id:
            track_weights[owner_id][entry_id] += 2.5
            track_meta[entry_id] = ((artist or "").strip().lower(), int(palette_id or 0) % 64, bpm)

    user_ids = sorted(track_weights)
    if not user_ids:
        return TasteMatrix([], np.zeros((0, 0), dtype=np.float32), {})

    artists = sorted({meta[0] for meta in track_meta.values()})
    artist_idx = {a: i for i, a in enumerate(artists)}
    memberships = db.execute(select(GroupMember.user_id, GroupMember.group_id)).all()
    groups = sorted({g for _, g in memberships})
    group_idx = {g: i for i, g in enumerate(groups)}

    a_block = np.zeros((len(user_ids), max(1, len(artists))), dtype=np.float32)
    b_block = np.zeros((len(user_ids), len(BPM_BINS) - 1), dtype=np.float32)
    g_block = np.zeros((len(user_ids), max(1, len(groups))), dtype=np.float32)
    p_block = np.zeros((len(user_ids), 16), dtype=np.float32)
    user_pos = {u: i for i, u in enumerate(user_ids)}

    for uid, weights in track_weights.items():
        row = user_pos[uid]
        for entry_id, weight in weights.items():
            artist, pal_id, bpm = track_meta[entry_id]
            w_log = float(np.log1p(weight))
            a_block[row, artist_idx[artist]] += w_log
            p_block[row, pal_id % 16] += w_log
            if bpm:
                b_idx = int(np.clip(np.searchsorted(BPM_BINS, bpm, side="right") - 1, 0, len(BPM_BINS) - 2))
                b_block[row, b_idx] += w_log

    for uid, gid in memberships:
        if uid in user_pos:
            g_block[user_pos[uid], group_idx[gid]] = 1.0

    doc_freq = (a_block > 0).sum(axis=0)
    idf = (np.log((1.0 + len(user_ids)) / (1.0 + doc_freq)) + 1.0).astype(np.float32)
    a_block *= idf

    matrix = np.hstack(
        [_l2_float32(a_block), _l2_float32(b_block) * 0.6, _l2_float32(g_block) * 0.4, _l2_float32(p_block) * 0.4]
    ).astype(np.float32, copy=False)
    return TasteMatrix(user_ids, matrix, {u: dict(w) for u, w in track_weights.items()})


def compute_and_store_snapshots(db: Session, k: int | None = None) -> dict[str, Any]:
    """Run batch clustering in the worker, update User.cluster_id and persist snapshots for <10ms API reads."""
    from sqlalchemy import select

    from app.core.utils import utcnow
    from app.models import SystemSnapshot, User

    taste = build_taste_matrix(db)
    n = len(taste.user_ids)
    now_iso = utcnow().isoformat()

    if n == 0:
        empty_payload: dict[str, Any] = {
            "algorithm": "kmeans++_float32",
            "computed_at": now_iso,
            "k": 0,
            "users": 0,
            "silhouette": None,
            "clusters": [],
            "neighbors": {},
            "recommendations": {},
        }
        _upsert_snapshot(db, SNAPSHOT_KEY_CLUSTERS, empty_payload)
        db.commit()
        return empty_payload

    chosen_k = k if k is not None else max(1, min(8, int(round(np.sqrt(max(2, n) / 2.0)))))
    chosen_k = max(1, min(chosen_k, n))
    labels, _centroids, inertia = kmeans(taste.matrix, chosen_k)
    sil_score = silhouette(taste.matrix, labels)

    user_rows = db.execute(
        select(User.id, User.username, User.palette_id).where(User.id.in_(taste.user_ids))
    ).all()
    user_info = {uid: (uname, int(pal or 0) % 64) for uid, uname, pal in user_rows}

    for idx, uid in enumerate(taste.user_ids):
        user_obj = db.get(User, uid)
        if user_obj is not None:
            user_obj.cluster_id = int(labels[idx])

    clusters_out: list[dict[str, Any]] = []
    for cid in range(chosen_k):
        member_indices = np.where(labels == cid)[0]
        members = [taste.user_ids[i] for i in member_indices]
        arch_name, arch_sub, arch_summary = CLUSTER_ARCHETYPES[cid % len(CLUSTER_ARCHETYPES)]
        palettes = [user_info[m][1] for m in members if m in user_info]
        accent_pals = list(dict.fromkeys(palettes))[:3] or [0, 2, 3]
        while len(accent_pals) < 3:
            accent_pals.append((accent_pals[-1] + 2) % 64)
        seed_int = int.from_bytes(hashlib.sha256(f"cluster:{cid}:{len(members)}".encode()).digest()[:4], "little")
        cluster_genome = (1) | (2 << 2) | (1 << 4) | (0 << 6) | ((accent_pals[0] & 0x3F) << 8) | ((seed_int & 0x3FFFF) << 14)

        clusters_out.append(
            {
                "cluster_id": cid,
                "node_label": f"Nodo {cid + 1:02d}",
                "archetype": arch_name,
                "subtitle": arch_sub,
                "summary": arch_summary,
                "accent_palette_ids": accent_pals,
                "cluster_genome": int(cluster_genome),
                "member_count": len(members),
                "members": [
                    {"user_id": m, "username": user_info.get(m, ("anon", 0))[0], "palette_id": user_info.get(m, ("anon", 0))[1]}
                    for m in members[:50]
                ],
            }
        )

    normed = _l2_float32(taste.matrix)
    sim_matrix = normed @ normed.T
    neighbors_map: dict[str, list[dict[str, Any]]] = {}
    recs_map: dict[str, list[dict[str, Any]]] = {}

    for i, uid in enumerate(taste.user_ids):
        sims = sim_matrix[i]
        order = np.argsort(-sims)
        my_neighbors: list[dict[str, Any]] = []
        mine_tracks = set(taste.track_weights.get(uid, {}))
        cand_scores: dict[str, float] = defaultdict(float)

        for j in order:
            if j == i:
                continue
            other_id = taste.user_ids[int(j)]
            aff = float(sims[int(j)])
            if len(my_neighbors) < 20:
                uname, pal = user_info.get(other_id, ("anon", 0))
                my_neighbors.append(
                    {"user_id": other_id, "username": uname, "palette_id": pal, "affinity": round(aff, 4)}
                )
            if aff > 0 and len(my_neighbors) <= 25:
                for tid, weight in taste.track_weights.get(other_id, {}).items():
                    if tid not in mine_tracks:
                        cand_scores[tid] += aff * float(np.log1p(weight))

        neighbors_map[uid] = my_neighbors
        top_recs = sorted(cand_scores.items(), key=lambda kv: -kv[1])[:40]
        recs_map[uid] = [{"track_id": tid, "score": round(score, 4)} for tid, score in top_recs]

    payload = {
        "algorithm": "kmeans++_float32",
        "computed_at": now_iso,
        "k": chosen_k,
        "users": n,
        "inertia": round(inertia, 4),
        "silhouette": sil_score,
        "clusters": clusters_out,
        "neighbors": neighbors_map,
        "recommendations": recs_map,
    }
    _upsert_snapshot(db, SNAPSHOT_KEY_CLUSTERS, payload)
    db.commit()
    return payload


def read_clusters_snapshot(db: Session) -> dict[str, Any]:
    """Read the precomputed community snapshot in O(1) without running K-Means on the HTTP thread."""
    from app.models import SystemSnapshot

    snap = db.get(SystemSnapshot, SNAPSHOT_KEY_CLUSTERS)
    if snap is None or not isinstance(snap.payload_json, dict):
        return {
            "algorithm": "kmeans++_float32",
            "computed_at": None,
            "k": 0,
            "users": 0,
            "silhouette": None,
            "clusters": [],
            "neighbors": {},
            "recommendations": {},
        }
    return snap.payload_json


def default_cluster_card(user_palette_id: int = 0, cluster_id: int = 0) -> dict[str, Any]:
    """Fallback acoustic cluster card before the first daily batch snapshot has run."""
    arch_name, arch_sub, arch_summary = CLUSTER_ARCHETYPES[cluster_id % len(CLUSTER_ARCHETYPES)]
    pal = user_palette_id % 64
    genome = (1) | (2 << 2) | (1 << 4) | (0 << 6) | ((pal & 0x3F) << 8) | (4242 << 14)
    return {
        "cluster_id": cluster_id,
        "node_label": f"Nodo {cluster_id + 1:02d}",
        "archetype": arch_name,
        "subtitle": arch_sub,
        "accent_palette_ids": [pal, (pal + 2) % 64, (pal + 3) % 64],
        "cluster_genome": int(genome),
        "summary": arch_summary,
        "member_count": 1,
    }


def _upsert_snapshot(db: Session, key: str, payload: dict[str, Any]) -> None:
    """Write or update a SystemSnapshot with a content-derived ETag."""
    from app.core.utils import utcnow
    from app.models import SystemSnapshot

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = hashlib.sha256(encoded).hexdigest()[:24]
    existing = db.get(SystemSnapshot, key)
    if existing is None:
        db.add(SystemSnapshot(key=key, payload_json=payload, etag=etag, updated_at=utcnow()))
    else:
        existing.payload_json = payload
        existing.etag = etag
        existing.updated_at = utcnow()
