# Memory — DDB Native Vector Search

## Session Start

```bash
# Pull latest team knowledge from DynamoDB (incremental delta)
python3 ~/.ai-memory-vault/bin/ddb_sync.py pull 2>/dev/null || true
```

**Query order: DDB SearchVectors → FTS scan → full scan. Stop at first useful result.**

```bash
# Semantic search (DDB native)
python3 ~/.ai-memory-vault/bin/ddb_query.py query "<question>" --top 5

# Scope-limited search
python3 ~/.ai-memory-vault/bin/ddb_query.py query "<question>" --scope architecture

# Bench: DDB native vs ChromaDB side-by-side
python3 ~/.ai-memory-vault/bin/ddb_query.py bench "<question>"

# Table status
python3 ~/.ai-memory-vault/bin/ddb_query.py status
```

---

## Query-First Rule

**Before answering ANY question or calling ANY tool (Jira, AWS, code), query the knowledge base first.**

Extract keywords from the user's message. Run DDB query on those keywords.
Present what memory already knows before fetching fresh data.
Prefix answer with: *"From team memory: ..."*

---

## Save Knowledge

After any completed task, save confirmed findings:

```bash
# Check for conflicts first
python3 ~/.ai-memory-vault/bin/ddb_sync.py query-local "<scope>" "<tags>"

# Push new row to DDB
python3 ~/.ai-memory-vault/bin/ddb_sync.py push-row \
  --scope "<scope>" \
  --type "<type>" \
  --tags "<tags>" \
  --content "<content>"
```

**Store:** architecture, component behavior, known bugs, config, references, pending changes
**Never store:** user IDs, case-specific data, query result rows, timestamps

---

## Trigger Phrases

### `mem update`
Save session findings to DDB:
1. Check for existing rows with same scope+tags
2. Mark old row stale if conflict found
3. Insert new row with confirmed facts
4. Push to shared DDB (`ddb_sync.py push`)

### `ddb-health`
Check DDB table + vector index status:
```bash
python3 ~/.ai-memory-vault/bin/ddb_query.py status
```

### `bench <question>`
Run side-by-side latency comparison:
```bash
python3 ~/.ai-memory-vault/bin/ddb_query.py bench "<question>"
```

---

## When to Use DDB Native vs ChromaDB

| Situation | Use |
|---|---|
| No local model, running in CI/Lambda | DDB native |
| Daily dev queries, offline capability | ChromaDB |
| Benchmarking / comparing results | Both (`bench` command) |
| Private rows (never leave machine) | ChromaDB only |
| Team-shared knowledge, any machine | DDB native |

---

## Environment Variables

```bash
export DDB_TABLE="your-team-ai-memory"
export AWS_REGION="us-east-1"
export VECTOR_INDEX="memory-vector-index"   # optional, default shown
export EMBED_MODEL="all-MiniLM-L6-v2"       # optional, default shown
```
