#!/usr/bin/env python3
"""
setup-vector-index.py — Create a DynamoDB table with a vector search index.

Idempotent: safe to re-run — skips creation if table already exists.

Usage:
  python3 setup-vector-index.py
  DDB_TABLE=my-table AWS_REGION=us-west-2 python3 setup-vector-index.py

Environment variables:
  DDB_TABLE     — Table name (default: your-team-ai-memory)
  AWS_REGION    — AWS region (default: us-east-1)
  VECTOR_DIMS   — Vector dimensions (default: 384 for all-MiniLM-L6-v2)
  VECTOR_METRIC — Distance metric: COSINE or EUCLIDEAN (default: COSINE)

Table schema created:
  - Partition key: id (String)
  - GSI: scope-updated-index (scope HASH, updated_at RANGE) — for delta pulls
  - Vector index: memory-vector-index (COSINE, 384-dim, scope filterable)
  - Billing: PAY_PER_REQUEST (on-demand)
"""

import os
import sys
import time

TABLE_NAME    = os.environ.get("DDB_TABLE",      "your-team-ai-memory")
REGION        = os.environ.get("AWS_REGION",     "us-east-1")
VECTOR_DIMS   = int(os.environ.get("VECTOR_DIMS",  "384"))
VECTOR_METRIC = os.environ.get("VECTOR_METRIC",  "COSINE")
VECTOR_INDEX  = "memory-vector-index"

def main():
    try:
        import boto3
    except ImportError:
        print("✗ boto3 not found. Run: pip3 install 'boto3>=1.43.68'")
        sys.exit(1)

    client = boto3.client("dynamodb", region_name=REGION)

    # Check if table already exists
    try:
        resp = client.describe_table(TableName=TABLE_NAME)
        t = resp["Table"]
        print(f"✓ Table '{TABLE_NAME}' already exists (status: {t['TableStatus']}).")

        # Check vector index
        vsc = t.get("VectorSearchConfiguration", {})
        indexes = vsc.get("VectorIndexes", [])
        if any(vi["IndexName"] == VECTOR_INDEX for vi in indexes):
            for vi in indexes:
                if vi["IndexName"] == VECTOR_INDEX:
                    print(f"✓ Vector index '{VECTOR_INDEX}' exists "
                          f"(status: {vi.get('IndexStatus','?')}, "
                          f"{vi['DistanceMetric']}, {vi['Dimensions']}d).")
        else:
            print(f"⚠ Vector index '{VECTOR_INDEX}' not found on existing table.")
            print(f"  DDB does not support adding a vector index to an existing table.")
            print(f"  To add vector search: delete and recreate the table, or use a new table name.")
        return
    except client.exceptions.ResourceNotFoundException:
        pass

    print(f"Creating table '{TABLE_NAME}' in {REGION}...")
    print(f"  Vector index: {VECTOR_INDEX} ({VECTOR_METRIC}, {VECTOR_DIMS}d)")
    print(f"  Billing: PAY_PER_REQUEST")
    print()

    try:
        client.create_table(
            TableName=TABLE_NAME,
            AttributeDefinitions=[
                {"AttributeName": "id",         "AttributeType": "S"},
                {"AttributeName": "scope",      "AttributeType": "S"},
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
                        "DistanceMetric": VECTOR_METRIC,
                        "FilterableAttributes": [
                            {"AttributeName": "scope"},
                        ],
                    }
                ]
            },
            BillingMode="PAY_PER_REQUEST",
        )
    except Exception as e:
        print(f"✗ Failed to create table: {e}")
        sys.exit(1)

    # Wait for ACTIVE
    print("Waiting for table to become ACTIVE", end="", flush=True)
    for _ in range(60):
        time.sleep(5)
        print(".", end="", flush=True)
        try:
            resp = client.describe_table(TableName=TABLE_NAME)
            if resp["Table"]["TableStatus"] == "ACTIVE":
                print(" ACTIVE")
                break
        except Exception:
            pass
    else:
        print("\n⚠ Timed out waiting for ACTIVE. Check AWS console.")
        sys.exit(1)

    print()
    print(f"✓ Table '{TABLE_NAME}' created successfully.")
    print(f"  Vector index '{VECTOR_INDEX}' is being built — may take a few minutes.")
    print()
    print("Next steps:")
    print(f"  1. Check index status:  python3 bin/ddb_query.py status")
    print(f"  2. Push data:           python3 bin/ddb_sync.py push")
    print(f"  3. Query:               python3 bin/ddb_query.py query 'your question'")
    print(f"  4. Bench vs ChromaDB:   python3 bin/ddb_query.py bench 'your question'")


if __name__ == "__main__":
    main()
