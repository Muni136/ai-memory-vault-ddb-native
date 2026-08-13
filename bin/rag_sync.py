#!/opt/homebrew/bin/python3
"""
rag_sync.py — Sync non-stale memories from global_brain.db into a ChromaDB
vector store so they can be retrieved semantically.

Usage:
  python3 rag_sync.py sync              # index all non-stale rows
  python3 rag_sync.py summarize         # auto-generate one summary row per scope
  python3 rag_sync.py query "..."       # semantic search with weighted scoring
  python3 rag_sync.py query "..." --scope blaze --top 3
  python3 rag_sync.py conflict "..."    # check for conflicting rows before INSERT

Weighted scoring formula:
  score = semantic_similarity
        × confidence_weight   (confirmed=1.0, suspected=0.7, hypothesis=0.4)
        × recency_weight      (1 / (1 + days_old * 0.02))
        × corroboration_bonus (corroboration_count >= 2 → +20%)
        × stale_guard         (past stale_after → 0, already filtered)
"""

import argparse
import hashlib
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DB_PATH    = Path.home() / ".ai-memory-vault" / "global_brain.db"
CHROMA_PATH = Path.home() / ".ai-memory-vault" / "chroma"
COLLECTION = "memories"
EMBED_MODEL = "all-MiniLM-L6-v2"

# Confidence weights
CONFIDENCE_WEIGHTS = {
    "confirmed":  1.0,
    "suspected":  0.7,
    "hypothesis": 0.4,
}

CONFLICT_SIMILARITY_THRESHOLD = 0.15  # chroma distance — lower = more similar


def get_chroma_collection():
    import chromadb
    from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
    client = chromadb.PersistentClient(path=str(CHROMA_PATH))
    ef = SentenceTransformerEmbeddingFunction(model_name=EMBED_MODEL)
    return client.get_or_create_collection(COLLECTION, embedding_function=ef)


def load_non_stale_rows():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    now = int(time.time())
    rows = conn.execute(
        """
        SELECT id, scope, type, tags, content, updated_at,
               confidence, corroboration_count, times_surfaced, times_cited,
               evidence_url
        FROM memories
        WHERE (stale_after IS NULL OR stale_after > ?)
          AND content IS NOT NULL
        """,
        (now,),
    ).fetchall()
    conn.close()
    return rows


def _validated_confidence(row):
    """
    Enforce evidence-backed confidence:
    confirmed requires a real traceable source (Jira, GitLab, CloudWatch,
    Confluence, DDB query, business chat). Without evidence_url → suspected.
    The LLM must cite the source — never accept user assertion alone.
    """
    confidence  = row["confidence"] or "suspected"
    evidence    = row["evidence_url"] if "evidence_url" in row.keys() else None
    if confidence == "confirmed" and not evidence:
        return "suspected"
    return confidence


def compute_weighted_score(base_similarity, confidence, updated_at, corroboration_count):
    """
    Combine semantic similarity with quality signals.
    base_similarity: 0.0–1.0 (1 - chroma_distance)
    Returns: weighted score 0.0–1.2
    """
    # Confidence weight
    conf_w = CONFIDENCE_WEIGHTS.get(confidence or "suspected", 0.7)

    # Recency weight: decays slowly, ~50% weight after 25 days
    now_ts = int(time.time())
    days_old = max(0, (now_ts - (updated_at or now_ts)) / 86400)
    recency_w = 1.0 / (1.0 + days_old * 0.02)

    # Corroboration bonus: +20% if 2+ developers confirmed same fact
    corroboration_bonus = 1.2 if (corroboration_count or 1) >= 2 else 1.0

    return base_similarity * conf_w * recency_w * corroboration_bonus


def sync():
    col = get_chroma_collection()
    rows = load_non_stale_rows()
    if not rows:
        print("No non-stale rows to index.")
        return

    existing = col.get(include=["metadatas"])
    existing_hashes = {
        id_: meta.get("hash", "")
        for id_, meta in zip(existing["ids"], existing["metadatas"])
    }

    ids, docs, metas = [], [], []
    for r in rows:
        text = f"{r['tags'] or ''} {r['content'][:1024]}".strip()
        h = hashlib.sha1(text.encode()).hexdigest()
        if existing_hashes.get(str(r["id"])) == h:
            continue
        confidence = _validated_confidence(r)
        ids.append(str(r["id"]))
        docs.append(text)
        metas.append({
            "scope":               r["scope"] or "",
            "type":                r["type"] or "",
            "tags":                r["tags"] or "",
            "hash":                h,
            "confidence":          confidence,
            "corroboration_count": int(r["corroboration_count"] or 1),
            "updated_at":          int(r["updated_at"] or 0),
            "db_id":               str(r["id"]),
        })

    if ids:
        col.upsert(ids=ids, documents=docs, metadatas=metas)
    print(f"Upserted {len(ids)} changed rows (skipped {len(rows) - len(ids)} unchanged).")

    # Remove stale vectors
    existing_ids = set(col.get()["ids"])
    live = set(str(r["id"]) for r in rows)
    stale_ids = existing_ids - live
    if stale_ids:
        col.delete(ids=list(stale_ids))
        print(f"Removed {len(stale_ids)} stale vectors.")

    print(f"Indexed {len(ids)} memories into ChromaDB.")


def summarize():
    """Auto-generate one summary row per scope from its 5 most-recent non-summary rows."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    now = int(time.time())

    scopes = [r[0] for r in conn.execute(
        "SELECT DISTINCT scope FROM memories WHERE type != 'summary' AND (stale_after IS NULL OR stale_after > ?) AND content IS NOT NULL",
        (now,),
    ).fetchall()]

    updated = 0
    for scope in scopes:
        rows = conn.execute(
            """SELECT tags, content FROM memories
               WHERE scope=? AND type != 'summary'
                 AND (stale_after IS NULL OR stale_after > ?)
                 AND content IS NOT NULL
               ORDER BY updated_at DESC LIMIT 5""",
            (scope, now),
        ).fetchall()
        if not rows:
            continue

        parts = [f"{r['tags'] or 'note'}: {r['content'][:120]}" for r in rows]
        summary = f"{scope} ({len(rows)} recent): " + " | ".join(parts)
        summary = summary[:500]

        existing = conn.execute(
            "SELECT id FROM memories WHERE scope=? AND type='summary' AND (stale_after IS NULL OR stale_after > ?)",
            (scope, now),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE memories SET stale_after=?, stale_reason='auto-refreshed' WHERE id=?",
                (now, existing["id"]),
            )

        conn.execute(
            "INSERT INTO memories (scope, type, tags, content, updated_at, confidence) VALUES (?, 'summary', 'auto-summary', ?, ?, 'confirmed')",
            (scope, summary, now),
        )
        updated += 1

    conn.commit()
    conn.close()
    print(f"Generated {updated} summary rows.")


def query(text: str, scope, top: int):
    """Semantic search with weighted scoring."""
    import time as _time
    col = get_chroma_collection()
    where = {"scope": scope} if scope else None

    t0 = _time.perf_counter()
    # Fetch more than needed so we can re-rank after scoring
    fetch_n = min(top * 3, 20)
    results = col.query(
        query_texts=[text],
        n_results=fetch_n,
        where=where,
        include=["documents", "metadatas", "distances"],
    )
    latency_ms = round((_time.perf_counter() - t0) * 1000, 1)

    hits = list(zip(
        results["ids"][0],
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ))

    # Apply weighted scoring
    scored = []
    for id_, doc, meta, dist in hits:
        base_similarity = max(0.0, 1.0 - dist)
        weighted = compute_weighted_score(
            base_similarity,
            meta.get("confidence", "suspected"),  # already validated at sync time
            int(meta.get("updated_at", 0)),
            int(meta.get("corroboration_count", 1)),
        )
        scored.append((weighted, id_, doc, meta, dist))

    # Re-rank by weighted score
    scored.sort(key=lambda x: x[0], reverse=True)

    # Increment times_surfaced for top results
    conn = sqlite3.connect(DB_PATH)
    for weighted, id_, doc, meta, dist in scored[:top]:
        try:
            conn.execute("UPDATE memories SET times_surfaced = times_surfaced + 1 WHERE id=?", (id_,))
        except Exception:
            pass
    conn.commit()
    conn.close()

    print(f"{'─'*65}")
    print(f"  Query: {text[:60]}")
    print(f"  Backend: ChromaDB (local)  |  latency: {latency_ms}ms")
    print(f"{'─'*65}")
    for weighted, id_, doc, meta, dist in scored[:top]:
        conf     = meta.get("confidence", "suspected")
        corrob   = int(meta.get("corroboration_count", 1))
        scope_   = meta.get("scope", "")
        type_    = meta.get("type", "")
        corr_tag = f" [corroborated×{corrob}]" if corrob >= 2 else ""
        print(f"[id={id_} scope={scope_} type={type_} conf={conf}{corr_tag}]")
        print(f"  similarity={base_similarity:.3f} → weighted={weighted:.3f}")
        print(f"  {doc[:220]}")
        print()


def conflict_check(text: str, scope: str = None, threshold: float = CONFLICT_SIMILARITY_THRESHOLD):
    """
    Check if a new memory being saved conflicts with or duplicates an existing one.
    Returns list of potentially conflicting rows.
    """
    col = get_chroma_collection()
    where = {"scope": scope} if scope else None

    results = col.query(
        query_texts=[text],
        n_results=5,
        where=where,
        include=["documents", "metadatas", "distances"],
    )

    conflicts = []
    for id_, doc, meta, dist in zip(
        results["ids"][0],
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ):
        if dist <= threshold:
            conflicts.append({
                "id":         id_,
                "scope":      meta.get("scope"),
                "confidence": meta.get("confidence", "suspected"),
                "distance":   round(dist, 3),
                "content":    doc[:200],
            })

    if conflicts:
        print(f"\n⚠️  CONFLICT DETECTED — {len(conflicts)} similar row(s) found:")
        for c in conflicts:
            print(f"  [id={c['id']} scope={c['scope']} conf={c['confidence']} dist={c['distance']}]")
            print(f"  {c['content']}")
            print()
        print("ACTION: Review above. Mark old row stale if superseded, or increase corroboration_count if confirming.")
    else:
        print(f"✅ No conflicts found — safe to insert.")

    return conflicts


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("sync")
    sub.add_parser("summarize")

    q = sub.add_parser("query")
    q.add_argument("text")
    q.add_argument("--scope", default=None)
    q.add_argument("--top", type=int, default=5)

    c = sub.add_parser("conflict")
    c.add_argument("text")
    c.add_argument("--scope", default=None)
    c.add_argument("--threshold", type=float, default=CONFLICT_SIMILARITY_THRESHOLD)

    args = parser.parse_args()

    if args.cmd == "sync":
        sync()
    elif args.cmd == "summarize":
        summarize()
    elif args.cmd == "query":
        query(args.text, args.scope, args.top)
    elif args.cmd == "conflict":
        conflict_check(args.text, getattr(args, "scope", None), getattr(args, "threshold", CONFLICT_SIMILARITY_THRESHOLD))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
