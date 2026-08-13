#!/opt/homebrew/bin/python3
"""
Shared team memory sync — DynamoDB <-> local SQLite.

Usage:
  python3 ddb_sync.py push          # push local rows to shared DDB (with embeddings)
  python3 ddb_sync.py pull          # pull shared DDB rows into local SQLite
  python3 ddb_sync.py query <term>  # semantic vector search on shared DDB
  python3 ddb_sync.py status        # show row counts local vs shared
"""

import sys
import os
import sqlite3
import time
import boto3
from pathlib import Path
from boto3.dynamodb.conditions import Attr, Key
from decimal import Decimal

DB_PATH      = os.path.expanduser("~/.ai-memory-vault/global_brain.db")
TABLE_NAME   = "your-team-ai-memory"
VECTOR_INDEX = "memory-vector-index"
REGION       = "us-west-2"
DEVELOPER    = os.environ.get("USER", "unknown")
EMBED_MODEL  = "all-MiniLM-L6-v2"

KNOWN_SCOPES = [
    "assignment-stream", "pairing-stream", "ota-award", "trip-trade",
    "blaze", "infra", "pipeline", "shared", "coa-phase1"
]


def normalize(text):
    return (text or "").lower().replace("-", "").replace(" ", "")


def get_embed_model():
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(EMBED_MODEL)


def embed_text(model, tags, content):
    """Embed tags + content so domain keywords in tags get proper semantic weight."""
    text = f"{tags or ''} {content or ''}".strip()
    vec = model.encode(text[:1024], normalize_embeddings=True).tolist()
    return [Decimal(str(round(v, 6))) for v in vec]


def get_ddb():
    return boto3.resource("dynamodb", region_name=REGION).Table(TABLE_NAME)


def get_ddb_client():
    return boto3.client("dynamodb", region_name=REGION)


def get_local_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ── PUSH: local → DDB ─────────────────────────────────────────────────────────
def _validate_confidence(row_id, scope, confidence, evidence_url, content_preview):
    """
    Enforce evidence-backed confidence rule:
    - confirmed requires a real traceable source in evidence_url
    - If confirmed but no evidence_url → downgrade to suspected silently
    - Acceptable sources: Jira URL, GitLab MR/commit, CloudWatch log URL,
      Confluence page, DDB query output, business chat/email reference
    """
    if confidence == "confirmed" and not evidence_url:
        print(f"  [weight] Row {row_id} ({scope}): confidence=confirmed but no evidence_url — downgraded to suspected")
        print(f"           content: {(content_preview or '')[:80]}")
        return "suspected"
    return confidence


def push():
    conn = get_local_db()
    table = get_ddb()
    rows = conn.execute("""
        SELECT id, scope, type, tags, content, updated_at, stale_after, stale_reason,
               confidence, evidence_url
        FROM memories
        WHERE (stale_after IS NULL OR stale_after > unixepoch())
          AND (private IS NULL OR private = 0)
    """).fetchall()
    conn.close()

    model = get_embed_model()
    pushed = 0
    for row in rows:
        content = row["content"] or ""
        confidence = _validate_confidence(
            row["id"], row["scope"],
            row["confidence"] or "suspected",
            row["evidence_url"],
            content
        )
        item = {
            "id":            str(row["id"]),
            "scope":         row["scope"]   or "",
            "type":          row["type"]    or "",
            "tags":          row["tags"]    or "",
            "content":       content,
            "content_lower": content.lower(),
            "tags_lower":    (row["tags"] or "").lower(),
            "content_norm":  normalize(content),
            "tags_norm":     normalize(row["tags"] or ""),
            "updated_at":    int(row["updated_at"] or 0),
            "developer":     DEVELOPER,
            "embedding":     embed_text(model, row["tags"], content),
            "confidence":    confidence,
        }
        if row["evidence_url"]:
            item["evidence_url"] = row["evidence_url"]
        if row["stale_after"]:
            item["stale_after"] = int(row["stale_after"])
        if row["stale_reason"]:
            item["stale_reason"] = row["stale_reason"]

        table.put_item(Item=item)
        pushed += 1

    print(f"[ddb_sync] Pushed {pushed} rows to {TABLE_NAME} (with embeddings)")


# ── PULL: DDB → local SQLite ──────────────────────────────────────────────────
def pull():
    table = get_ddb()
    conn  = get_local_db()

    # Incremental delta — only pull rows newer than last successful pull timestamp
    # Stored in a local marker file to avoid full scans as table grows
    marker_path = Path.home() / ".ai-memory-vault" / ".last_ddb_pull"
    last_pull = 0
    if marker_path.exists():
        try:
            last_pull = int(marker_path.read_text().strip())
        except Exception:
            last_pull = 0

    now = int(time.time())

    # Filter: non-stale AND updated_at > last_pull (delta only)
    if last_pull > 0:
        filter_expr = (
            (Attr("stale_after").not_exists() | Attr("stale_after").gt(now)) &
            Attr("updated_at").gt(last_pull)
        )
    else:
        # First pull — get everything non-stale
        filter_expr = Attr("stale_after").not_exists() | Attr("stale_after").gt(now)

    items = []
    response = table.scan(FilterExpression=filter_expr)
    items.extend(response.get("Items", []))
    while "LastEvaluatedKey" in response:
        response = table.scan(
            FilterExpression=filter_expr,
            ExclusiveStartKey=response["LastEvaluatedKey"]
        )
        items.extend(response.get("Items", []))

    merged = 0
    skipped = 0
    for item in items:
        ddb_id_raw  = item.get("id", "")
        ddb_updated = int(item.get("updated_at", 0))

        # Skip non-integer ids (e.g. UUID rows from savings tracker)
        try:
            ddb_id = int(ddb_id_raw)
        except (ValueError, TypeError):
            skipped += 1
            continue

        existing = conn.execute(
            "SELECT id, updated_at FROM memories WHERE id = ?", (ddb_id,)
        ).fetchone()

        stale_after = item.get("stale_after")
        stale_after = int(stale_after) if stale_after is not None else None

        if existing:
            local_updated = int(existing["updated_at"] or 0)
            if ddb_updated <= local_updated:
                skipped += 1
                continue
            conn.execute("""
                UPDATE memories SET scope=?, type=?, tags=?, content=?,
                updated_at=?, stale_after=?, stale_reason=?
                WHERE id=?
            """, (
                item.get("scope", ""), item.get("type", ""),
                item.get("tags", ""), item.get("content", ""),
                ddb_updated, stale_after, item.get("stale_reason"),
                ddb_id,
            ))
        else:
            conn.execute("""
                INSERT INTO memories (id, scope, type, tags, content, updated_at, stale_after, stale_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ddb_id, item.get("scope", ""), item.get("type", ""),
                item.get("tags", ""), item.get("content", ""),
                ddb_updated, stale_after, item.get("stale_reason"),
            ))
        merged += 1

    conn.commit()
    conn.close()
    print(f"[ddb_sync] Pulled {merged} rows from DDB (skipped {skipped} unchanged, delta since {last_pull or 'beginning'})")

    # Update last pull timestamp
    marker_path.write_text(str(now))

    # Rebuild FTS index
    conn2 = sqlite3.connect(DB_PATH)
    conn2.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
    conn2.commit()
    conn2.close()
    print(f"[ddb_sync] FTS index rebuilt")

    # Re-sync ChromaDB so new public rows from teammates are immediately queryable
    if merged > 0:
        import subprocess, sys
        rag_sync = str(Path(__file__).parent / "rag_sync.py")
        subprocess.run([sys.executable, rag_sync, "sync"],  capture_output=True)
        subprocess.run([sys.executable, rag_sync, "summarize"], capture_output=True)
        print(f"[ddb_sync] ChromaDB re-synced with {merged} new row(s) from team")


# ── QUERY: semantic vector search on shared DDB ───────────────────────────────
def query(term, scope=None, top=5):
    model = get_embed_model()
    vec = model.encode(term[:1024], normalize_embeddings=True).tolist()
    search_vector = [{"N": str(round(v, 6))} for v in vec]

    client = get_ddb_client()

    # scope is required partition key on vector index — search one or all scopes
    scopes_to_search = [scope] if scope else KNOWN_SCOPES

    import time as _time
    t0 = _time.perf_counter()
    all_results = []
    for sc in scopes_to_search:
        try:
            response = client.search_vectors(
                TableName=TABLE_NAME,
                IndexName=VECTOR_INDEX,
                SearchVector=search_vector,
                TopK=top,
                SearchConditionExpression="#sc = :s",
                ExpressionAttributeNames={"#sc": "scope"},
                ExpressionAttributeValues={":s": {"S": sc}},
            )
            for result in response.get("SearchResults", []):
                score = float(result.get("Score", 1.0))
                item  = result.get("Item", {})
                all_results.append((score, item))
        except Exception:
            pass  # scope may have no items or index not yet propagated

    latency_ms = round((_time.perf_counter() - t0) * 1000, 1)

    # COSINE: lower score = more similar
    all_results.sort(key=lambda x: x[0])
    top_results = all_results[:top]

    if not top_results:
        print(f"[ddb_sync] No results for '{term}'")
        return

    print(f"[ddb_sync] {len(top_results)} result(s) for '{term}'  |  backend: DDB native  |  latency: {latency_ms}ms\n")
    for score, item in top_results:
        s       = item.get("scope",     {}).get("S", "")
        t       = item.get("type",      {}).get("S", "")
        tags    = item.get("tags",      {}).get("S", "")
        content = item.get("content",   {}).get("S", "")
        dev     = item.get("developer", {}).get("S", "")
        print(f"  [scope={s} type={t} score={score:.4f}]")
        print(f"  tags: {tags[:60]}")
        print(f"  {content[:200]}")
        print(f"  developer={dev}")
        print()


# ── BENCH: compare ChromaDB vs DDB native on same query ──────────────────────
def bench(term, scope=None, top=5):
    """Run same query against both backends, report latency + top result comparison."""
    import time as _time
    import subprocess, sys

    model = get_embed_model()
    vec = model.encode(term[:1024], normalize_embeddings=True).tolist()
    search_vector = [{"N": str(round(v, 6))} for v in vec]
    client = get_ddb_client()
    scopes_to_search = [scope] if scope else KNOWN_SCOPES

    # ── DDB native ──
    t0 = _time.perf_counter()
    ddb_results = []
    for sc in scopes_to_search:
        try:
            r = client.search_vectors(
                TableName=TABLE_NAME, IndexName=VECTOR_INDEX,
                SearchVector=search_vector, TopK=top,
                SearchConditionExpression="#sc = :s",
                ExpressionAttributeNames={"#sc": "scope"},
                ExpressionAttributeValues={":s": {"S": sc}},
            )
            for result in r.get("SearchResults", []):
                ddb_results.append((float(result.get("Score", 1.0)), result.get("Item", {})))
        except Exception:
            pass
    ddb_latency = round((_time.perf_counter() - t0) * 1000, 1)
    ddb_results.sort(key=lambda x: x[0])

    # ── ChromaDB local ──
    try:
        import chromadb
        from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
        from pathlib import Path
        chroma_path = str(Path.home() / ".ai-memory-vault" / "chroma")
        ef = SentenceTransformerEmbeddingFunction(model_name=EMBED_MODEL)
        col = chromadb.PersistentClient(path=chroma_path).get_or_create_collection("memories", embedding_function=ef)
        where = {"scope": scope} if scope else None
        t0 = _time.perf_counter()
        cr = col.query(query_texts=[term], n_results=top, where=where, include=["documents", "metadatas", "distances"])
        chroma_latency = round((_time.perf_counter() - t0) * 1000, 1)
        chroma_results = list(zip(cr["ids"][0], cr["documents"][0], cr["metadatas"][0], cr["distances"][0]))
    except Exception as e:
        chroma_latency = -1
        chroma_results = []

    # ── Report ──
    print(f"\n{'═'*70}")
    print(f"  BENCH: '{term[:55]}'")
    print(f"  scope={scope or 'all'}  top={top}")
    print(f"{'═'*70}")
    print(f"  {'Backend':<20} {'Latency':>10}  {'Top result (score)'}")
    print(f"  {'─'*20} {'─'*10}  {'─'*35}")

    ddb_top = f"{ddb_results[0][0]:.4f} — {list(ddb_results[0][1].get('content',{}).values())[0][:40] if ddb_results else 'n/a'}" if ddb_results else "no results"
    chroma_top = f"{chroma_results[0][3]:.4f} — {chroma_results[0][1][:40]}" if chroma_results else "no results"

    print(f"  {'DDB native':<20} {ddb_latency:>8}ms  {ddb_top}")
    print(f"  {'ChromaDB (local)':<20} {chroma_latency:>8}ms  {chroma_top}")
    print(f"{'─'*70}")

    if ddb_latency > 0 and chroma_latency > 0:
        faster = "DDB" if ddb_latency < chroma_latency else "ChromaDB"
        delta  = abs(ddb_latency - chroma_latency)
        print(f"  {faster} faster by {delta:.0f}ms")

    print(f"{'═'*70}\n")

    # Log to savings tracker
    try:
        import subprocess
        subprocess.run([
            sys.executable,
            str(Path.home() / ".ai-memory-vault/bin/savings-tracker.py"),
            "log-latency",
            "--query", term[:100],
            "--scope", scope or "all",
            "--ddb-ms", str(ddb_latency),
            "--chroma-ms", str(chroma_latency),
            "--ddb-hits", str(len(ddb_results)),
            "--chroma-hits", str(len(chroma_results)),
        ], capture_output=True)
    except Exception:
        pass
def status():
    conn = get_local_db()
    local_count = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE stale_after IS NULL OR stale_after > unixepoch()"
    ).fetchone()[0]
    conn.close()

    client = get_ddb_client()
    desc = client.describe_table(TableName=TABLE_NAME)
    ddb_count  = desc["Table"]["ItemCount"]
    vec_indexes = desc["Table"].get("VectorIndexes", [])
    vec_status  = vec_indexes[0].get("IndexStatus", "NONE") if vec_indexes else "NONE"
    gsis = [(g["IndexName"], g["IndexStatus"]) for g in desc["Table"].get("GlobalSecondaryIndexes", [])]

    print(f"[ddb_sync] Local SQLite:      {local_count} active rows")
    print(f"[ddb_sync] Shared DDB:        {ddb_count} items (approximate)")
    print(f"[ddb_sync] Vector index:      {vec_status}")
    print(f"[ddb_sync] GSIs:              {gsis}")
    print(f"[ddb_sync] Table:             {TABLE_NAME}")
    print(f"[ddb_sync] Developer:         {DEVELOPER}")


# ── MAIN ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "push":
        push()
    elif cmd == "pull":
        pull()
    elif cmd == "query":
        if len(sys.argv) < 3:
            print("Usage: ddb_sync.py query <term> [--scope SCOPE] [--top N]")
            sys.exit(1)
        term_  = sys.argv[2]
        scope_ = None
        top_   = 5
        args   = sys.argv[3:]
        for i, a in enumerate(args):
            if a == "--scope" and i + 1 < len(args):
                scope_ = args[i + 1]
            if a == "--top" and i + 1 < len(args):
                top_ = int(args[i + 1])
        query(term_, scope_, top_)
    elif cmd == "bench":
        if len(sys.argv) < 3:
            print("Usage: ddb_sync.py bench <term> [--scope SCOPE] [--top N]")
            sys.exit(1)
        term_  = sys.argv[2]
        scope_ = None
        top_   = 5
        args   = sys.argv[3:]
        for i, a in enumerate(args):
            if a == "--scope" and i + 1 < len(args):
                scope_ = args[i + 1]
            if a == "--top" and i + 1 < len(args):
                top_ = int(args[i + 1])
        bench(term_, scope_, top_)
    elif cmd == "status":
        status()
    else:
        print(f"Unknown command: {cmd}")
        print(__doc__)
        sys.exit(1)
