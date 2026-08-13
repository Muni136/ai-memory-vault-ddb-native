#!/usr/bin/env python3
"""
ddb_query.py — Standalone DDB native vector search wrapper.

No SQLite, no ChromaDB, no local vector store required.
Uses DynamoDB SearchVectors API directly (boto3 >= 1.43.68).

Usage:
  python3 ddb_query.py query "your question"
  python3 ddb_query.py query "your question" --scope architecture --top 5
  python3 ddb_query.py bench "your question"
  python3 ddb_query.py create-table
  python3 ddb_query.py status

Environment variables:
  DDB_TABLE     — DynamoDB table name (required)
  AWS_REGION    — AWS region (default: us-east-1)
  VECTOR_INDEX  — Vector index name (default: memory-vector-index)
  EMBED_MODEL   — Sentence transformer model (default: all-MiniLM-L6-v2)
"""

import os
import sys
import json
import time
import argparse

# ── Config ────────────────────────────────────────────────────────────────────
TABLE_NAME   = os.environ.get("DDB_TABLE",    "your-team-ai-memory")
REGION       = os.environ.get("AWS_REGION",   "us-east-1")
VECTOR_INDEX = os.environ.get("VECTOR_INDEX", "memory-vector-index")
EMBED_MODEL  = os.environ.get("EMBED_MODEL",  "all-MiniLM-L6-v2")
VECTOR_DIMS  = 384

# Known scopes — SearchVectors requires a partition key filter.
# Add your team's scopes here, or pass --scope to search a single one.
DEFAULT_SCOPES = [
    "architecture", "component", "behavior", "known-bug",
    "config", "reference", "pipeline", "shared",
]

# ── Clients ───────────────────────────────────────────────────────────────────
_ddb_client = None
_embed_model = None

def get_ddb_client():
    global _ddb_client
    if _ddb_client is None:
        import boto3
        _ddb_client = boto3.client("dynamodb", region_name=REGION)
    return _ddb_client

def get_embed_model():
    global _embed_model
    if _embed_model is None:
        from sentence_transformers import SentenceTransformer
        _embed_model = SentenceTransformer(EMBED_MODEL)
    return _embed_model

def embed(text: str) -> list:
    """Encode text to 384-dim vector, return as DDB L[N] format."""
    model = get_embed_model()
    vec = model.encode(text[:1024], normalize_embeddings=True).tolist()
    return [{"N": str(round(v, 6))} for v in vec]

# ── Core operations ───────────────────────────────────────────────────────────

def create_table():
    """Create DynamoDB table with vector index. Idempotent — skips if exists."""
    import boto3
    client = get_ddb_client()

    try:
        client.describe_table(TableName=TABLE_NAME)
        print(f"✓ Table '{TABLE_NAME}' already exists.")
        return
    except client.exceptions.ResourceNotFoundException:
        pass

    print(f"Creating table '{TABLE_NAME}' in {REGION}...")
    client.create_table(
        TableName=TABLE_NAME,
        AttributeDefinitions=[
            {"AttributeName": "id",    "AttributeType": "S"},
            {"AttributeName": "scope", "AttributeType": "S"},
            {"AttributeName": "updated_at", "AttributeType": "N"},
        ],
        KeySchema=[
            {"AttributeName": "id", "KeyType": "HASH"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "scope-updated-index",
                "KeySchema": [
                    {"AttributeName": "scope",      "KeyType": "HASH"},
                    {"AttributeName": "updated_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        VectorSearchConfiguration={
            "VectorIndexes": [
                {
                    "IndexName": VECTOR_INDEX,
                    "VectorAttributeName": "embedding",
                    "Dimensions": VECTOR_DIMS,
                    "DistanceMetric": "COSINE",
                    "FilterableAttributes": [
                        {"AttributeName": "scope"},
                    ],
                }
            ]
        },
        BillingMode="PAY_PER_REQUEST",
    )

    print("Waiting for table to become ACTIVE...")
    waiter = boto3.client("dynamodb", region_name=REGION).get_waiter("table_exists")
    waiter.wait(TableName=TABLE_NAME)
    print(f"✓ Table '{TABLE_NAME}' created with vector index '{VECTOR_INDEX}'.")
    print(f"  Vector index may take a few minutes to become ACTIVE.")


def status():
    """Show table + vector index status."""
    client = get_ddb_client()
    try:
        resp = client.describe_table(TableName=TABLE_NAME)
        t = resp["Table"]
        print(f"Table:  {TABLE_NAME}")
        print(f"Status: {t['TableStatus']}")
        print(f"Items:  {t.get('ItemCount', '?')}")
        print(f"Region: {REGION}")

        # Vector index status
        vsc = t.get("VectorSearchConfiguration", {})
        for vi in vsc.get("VectorIndexes", []):
            print(f"Vector index: {vi['IndexName']} — {vi.get('IndexStatus', '?')} "
                  f"({vi['DistanceMetric']}, {vi['Dimensions']}d)")
    except Exception as e:
        print(f"✗ Could not describe table: {e}")
        sys.exit(1)


def query(term: str, scope: str = None, top: int = 5, verbose: bool = False):
    """Semantic search via DDB SearchVectors."""
    search_vector = embed(term)
    client = get_ddb_client()
    scopes_to_search = [scope] if scope else DEFAULT_SCOPES

    t0 = time.perf_counter()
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
        except Exception as e:
            if verbose:
                print(f"  [skip] scope={sc}: {e}", file=sys.stderr)

    latency_ms = round((time.perf_counter() - t0) * 1000, 1)

    # COSINE: lower score = more similar
    all_results.sort(key=lambda x: x[0])
    top_results = all_results[:top]

    print(f"\nDDB native search: '{term}'  ({latency_ms}ms, {len(top_results)} results)\n")
    for i, (score, item) in enumerate(top_results, 1):
        scope_val   = item.get("scope",   {}).get("S", "?")
        tags_val    = item.get("tags",    {}).get("S", "")
        content_val = item.get("content", {}).get("S", "")
        print(f"  [{i}] score={score:.4f}  scope={scope_val}  tags={tags_val}")
        print(f"       {content_val[:200]}")
        print()

    return top_results


def bench(term: str, scope: str = None, top: int = 5):
    """
    Run the same query against DDB native SearchVectors AND local ChromaDB.
    Prints side-by-side latency + top result comparison.
    ChromaDB path is skipped gracefully if not installed.
    """
    search_vector = embed(term)
    client = get_ddb_client()
    scopes_to_search = [scope] if scope else DEFAULT_SCOPES

    # ── DDB native ──────────────────────────────────────────────────────────
    t0 = time.perf_counter()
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
    ddb_latency = round((time.perf_counter() - t0) * 1000, 1)
    ddb_results.sort(key=lambda x: x[0])

    # ── ChromaDB local ───────────────────────────────────────────────────────
    chroma_latency = None
    chroma_results = []
    try:
        import chromadb
        from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
        from pathlib import Path

        chroma_path = str(Path.home() / ".ai-memory-vault" / "chroma")
        ef = SentenceTransformerEmbeddingFunction(model_name=EMBED_MODEL)
        chroma_client = chromadb.PersistentClient(path=chroma_path)
        collection = chroma_client.get_collection("memories", embedding_function=ef)

        t1 = time.perf_counter()
        where = {"scope": scope} if scope else None
        res = collection.query(
            query_texts=[term], n_results=top,
            where=where, include=["documents", "metadatas", "distances"]
        )
        chroma_latency = round((time.perf_counter() - t1) * 1000, 1)

        docs      = res["documents"][0]
        metas     = res["metadatas"][0]
        distances = res["distances"][0]
        for doc, meta, dist in zip(docs, metas, distances):
            chroma_results.append((dist, meta, doc))
    except Exception as e:
        chroma_latency = None

    # ── Report ───────────────────────────────────────────────────────────────
    print(f"\n{'='*60}")
    print(f"BENCH: '{term}'")
    print(f"{'='*60}")
    print(f"  DDB native:  {ddb_latency}ms  ({len(ddb_results)} results)")
    if chroma_latency is not None:
        print(f"  ChromaDB:    {chroma_latency}ms  ({len(chroma_results)} results)")
        winner = "ChromaDB" if chroma_latency < ddb_latency else "DDB native"
        delta  = abs(ddb_latency - chroma_latency)
        print(f"  Winner:      {winner} by {delta}ms")
    else:
        print(f"  ChromaDB:    not available (install chromadb + sentence-transformers)")
    print()

    print("  Top DDB result:")
    if ddb_results:
        score, item = ddb_results[0]
        print(f"    score={score:.4f}  scope={item.get('scope',{}).get('S','?')}")
        print(f"    {item.get('content',{}).get('S','')[:150]}")
    else:
        print("    (no results)")

    if chroma_results:
        print("\n  Top ChromaDB result:")
        dist, meta, doc = chroma_results[0]
        print(f"    dist={dist:.4f}  scope={meta.get('scope','?')}")
        print(f"    {doc[:150]}")

    print(f"\n{'='*60}\n")


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="DDB native vector search — query, bench, create-table, status"
    )
    subparsers = parser.add_subparsers(dest="command")

    # query
    p_query = subparsers.add_parser("query", help="Semantic search via DDB SearchVectors")
    p_query.add_argument("term", help="Search term or question")
    p_query.add_argument("--scope", default=None, help="Limit to a specific scope")
    p_query.add_argument("--top",   type=int, default=5, help="Number of results (default 5)")
    p_query.add_argument("--verbose", action="store_true", help="Show per-scope errors")

    # bench
    p_bench = subparsers.add_parser("bench", help="Compare DDB native vs ChromaDB latency")
    p_bench.add_argument("term", help="Search term or question")
    p_bench.add_argument("--scope", default=None)
    p_bench.add_argument("--top",   type=int, default=5)

    # create-table
    subparsers.add_parser("create-table", help="Create DDB table with vector index")

    # status
    subparsers.add_parser("status", help="Show table and vector index status")

    args = parser.parse_args()

    if args.command == "query":
        query(args.term, scope=args.scope, top=args.top, verbose=args.verbose)
    elif args.command == "bench":
        bench(args.term, scope=args.scope, top=args.top)
    elif args.command == "create-table":
        create_table()
    elif args.command == "status":
        status()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
