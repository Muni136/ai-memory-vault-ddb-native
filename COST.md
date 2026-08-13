# Cost Model — DDB Native Vector Search

## DDB Vector Search Units (VSU)

Each `SearchVectors` call consumes VSUs based on the number of vectors scanned.

| Vectors in table | VSU per query | Cost per 1,000 queries |
|-----------------|---------------|----------------------|
| 100             | ~0.1          | ~$0.001              |
| 1,000           | ~1.0          | ~$0.013              |
| 10,000          | ~10.0         | ~$0.13               |

VSU pricing (us-east-1 / us-west-2): **$0.10 per VSU-hour** (on-demand).

At typical team usage (50–100 queries/day per dev), VSU cost is **< $0.20/dev/month**.

---

## ChromaDB Hybrid vs DDB-Only

| | DDB-only | ChromaDB hybrid |
|---|---|---|
| Setup | No local model needed | ~100MB MiniLM download |
| Query latency | ~400–600ms | ~80–150ms |
| Works offline | No | Yes |
| Private rows | No (all in DDB) | Yes (local only) |
| Team-shared | Yes | Yes (via delta pull) |
| Monthly cost | ~$0.20/dev | ~$0.01/dev (DDB mostly idle) |

**Rule of thumb:**
- Team of 1–3, no private rows needed → DDB-only is fine
- Team of 4+, daily usage, private rows → ChromaDB hybrid pays for itself immediately

---

## DDB Table Costs (non-vector)

| Operation | Cost |
|---|---|
| Write (push new memory row) | ~$0.00125 per row |
| Read (delta pull, FTS scan) | ~$0.0003 per query |
| Storage | $0.25/GB/month (negligible at <10MB) |

**Total steady-state cost at 10 devs: < $0.50/month.**

---

## When VSU is Worth It

1. **No local machine** — running in CI, Lambda, or a container where installing MiniLM isn't practical
2. **True serverless agent** — no persistent disk, DDB is the only store
3. **Benchmarking** — `ddb_sync.py bench` runs both backends side-by-side to compare results + latency

For everything else, ChromaDB hybrid is faster and cheaper after the one-time model download.
