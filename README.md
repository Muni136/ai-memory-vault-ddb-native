# AI Memory Vault — DDB Native Vector Search

**Persistent AI memory for engineering teams using DynamoDB native vector search.**

An extension of [ai-memory-vault](https://github.com/Muni136/ai-memory-vault) that replaces
ChromaDB with DynamoDB's built-in `SearchVectors` API as the primary query path.
No local vector store, no MiniLM required — just AWS credentials and boto3 >= 1.43.68.

---

## Why DDB Native?

DynamoDB added native vector search (GA August 2026). For teams already on AWS, this means:

- **No local model install** — embeddings are stored in DDB, search runs server-side
- **Zero disk footprint** — no ChromaDB data directory, no ~100MB model cache
- **Works anywhere** — CI pipelines, Lambda, containers, new machines with just `boto3`
- **Team-shared by default** — one table, everyone queries the same knowledge

The tradeoff: ~400–600ms per query vs ~80–150ms with local ChromaDB. For most use cases that's fine.
For high-frequency daily dev queries, the [hybrid setup](#hybrid-mode-ddb--chromadb) pays off.

---

## Architecture

```
┌─────────────────────────────────────────────┐
│              Kiro Agent (IDE)               │
│         Query-First: DB before tools        │
└──────────────────┬──────────────────────────┘
                   │
         ┌─────────▼─────────────────┐
         │  DynamoDB                 │
         │  SearchVectors API        │  ← primary query path
         │  COSINE, 384-dim          │
         │  scope partition key      │
         └─────────┬─────────────────┘
                   │
         ┌─────────▼─────────┐
         │  ChromaDB (RAG)   │  ← optional hybrid layer
         │  all-MiniLM-L6-v2 │    for offline / private rows
         └───────────────────┘
```

**Lookup order:** DDB SearchVectors → FTS scan → full scan. Stops at first useful result.

---

## Quick Start

### Prerequisites
- Python 3.11+
- AWS CLI with credentials configured (`aws configure` or `aws sso login`)
- boto3 >= 1.43.68: `pip3 install 'boto3>=1.43.68'`
- sentence-transformers (for embeddings at write time): `pip3 install sentence-transformers`

### Setup

```bash
git clone https://github.com/Muni136/ai-memory-vault-ddb-native.git
cd ai-memory-vault-ddb-native

# Install dependencies
pip3 install -r requirements.txt

# Set your table name and region
export DDB_TABLE="your-team-ai-memory"
export AWS_REGION="us-east-1"

# Create DynamoDB table with vector index (one-time, idempotent)
python3 bin/setup-vector-index.py

# Verify table + index status
python3 bin/ddb_query.py status
```

### Copy steering file to your IDE

```bash
# Kiro
cp steering/memory-ddb-native.md ~/.kiro/steering/

# Amazon Q Developer
cp steering/memory-ddb-native.md .amazonq/instructions.md

# GitHub Copilot
cp steering/memory-ddb-native.md .github/copilot-instructions.md

# Cursor
cp steering/memory-ddb-native.md .cursorrules
```

Restart your IDE after copying.

---

## Usage

### Query

```bash
# Semantic search
python3 bin/ddb_query.py query "how does the retry logic work"

# Limit to a scope
python3 bin/ddb_query.py query "lambda timeout" --scope architecture --top 3

# Table status
python3 bin/ddb_query.py status
```

### Benchmark — DDB native vs ChromaDB

```bash
python3 bin/ddb_query.py bench "step function failure investigation"
```

Example output:
```
============================================================
BENCH: 'step function failure investigation'
============================================================
  DDB native:  487ms  (5 results)
  ChromaDB:    132ms  (5 results)
  Winner:      ChromaDB by 355ms

  Top DDB result:
    score=0.1823  scope=architecture
    Step function failure root causes: (1) missing DDB record...

  Top ChromaDB result:
    dist=0.1791  scope=architecture
    Step function failure root causes: (1) missing DDB record...
============================================================
```

### Push team knowledge to DDB

```bash
# Push all local rows (public only) to DDB with embeddings
python3 bin/ddb_sync.py push

# Pull latest team rows (incremental delta)
python3 bin/ddb_sync.py pull
```

---

## What's Included

| File | Purpose |
|---|---|
| `bin/ddb_query.py` | Standalone DDB native search — query, bench, create-table, status |
| `bin/setup-vector-index.py` | Create DDB table with vector index (idempotent) |
| `bin/ddb_sync.py` | Push/pull team knowledge + bench mode |
| `steering/memory-ddb-native.md` | IDE steering file — DDB-first query order |
| `COST.md` | VSU pricing, DDB-only vs hybrid cost breakdown |

---

## Hybrid Mode (DDB + ChromaDB)

For teams that want offline capability or private rows alongside DDB native search:

```bash
# Install ChromaDB + local model
pip3 install chromadb sentence-transformers

# Sync local SQLite → ChromaDB
python3 bin/rag_sync.py sync

# Bench mode runs both automatically
python3 bin/ddb_query.py bench "your question"
```

Private rows (never pushed to DDB) live only in local ChromaDB.
Public rows sync both ways — push to DDB, pull delta at session start.

See [ai-memory-vault](https://github.com/Muni136/ai-memory-vault) for the full hybrid setup.

---

## DDB Table Schema

```
Partition key:  id (String)
GSI:            scope-updated-index (scope HASH, updated_at RANGE)
Vector index:   memory-vector-index (COSINE, 384-dim, scope filterable)
Billing:        PAY_PER_REQUEST
```

Vector embeddings: `all-MiniLM-L6-v2` (384-dim), stored as DDB `L` type of `N` values.
Text encoded: `tags + content` concatenated for better domain keyword matching.

---

## Cost

At typical team usage (50–100 queries/day per dev):

| Setup | Monthly cost / dev |
|---|---|
| DDB-only | ~$0.20 |
| ChromaDB hybrid | ~$0.01 (DDB mostly idle) |

Full breakdown: [COST.md](COST.md)

---

## Adapting to Other AI IDEs

| IDE / Agent | Steering file location |
|---|---|
| **Kiro** | `~/.kiro/steering/*.md` |
| **Amazon Q Developer** | `.amazonq/instructions.md` |
| **GitHub Copilot** | `.github/copilot-instructions.md` |
| **GitLab Duo** | `.gitlab/duo/instructions.md` |
| **Cursor** | `.cursorrules` |
| **Windsurf** | `.windsurfrules` |
| **Claude (claude.ai Projects)** | Paste into Project Instructions |
| **Claude Desktop (MCP)** | Add to system prompt in `claude_desktop_config.json` |

---

## Requirements

- Python 3.11+
- AWS CLI + credentials
- boto3 >= 1.43.68 (DDB vector search SDK — released August 2026)
- sentence-transformers >= 2.2.0 (for embedding at write time)
- macOS or WSL2

---

## Related

- [ai-memory-vault](https://github.com/Muni136/ai-memory-vault) — Full setup with ChromaDB hybrid, MCP integration, web UI

---

## License

MIT
