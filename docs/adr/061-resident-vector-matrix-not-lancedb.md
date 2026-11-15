# ADR-061: Vector search stays brute-force numpy over a resident matrix, not LanceDB or an ANN index

- Status: accepted
- Date: 2026-11-12
- Spec: docs/specs/vector-matrix-cache

## Context
The archive held many embedded chunks (1024-dim e5, hundreds of MB) on 2026-11-11, just under the 50 000-chunk
scale warning that ROADMAP N18 tied to an sqlite-vec ANN index. The owner asked what to take from LanceDB.
A measurement on the live DB showed the cosine itself costs ~10 ms; each vector call spent ~200 ms decoding
every BLOB and ~250 ms on the record filter, and query rewrite repeated the call up to four times.
LanceDB's own docs (read 2026-11-11, lancedb 0.41.0) say a vector index is "unnecessary overhead" at about
100K rows or fewer.

## Options
1. Adopt LanceDB (embedded) - columnar store, hybrid search, versioning; but single-table atomicity only, manual
   `optimize()`, readers in other processes stale by default, open concurrent-upsert duplicate bugs, monthly
   breaking 0.x releases, no Ukrainian stemmer in its FTS. Three processes write Recall's store.
2. sqlite-vec / any ANN index now - solves a latency the cosine does not have, loses exact recall.
3. Keep brute-force numpy, make the matrix resident and memoize the allowed-id list per filter - no new
   dependency, identical rankings.

## Decision
Option 3 (4.45.0). The cost was I/O, not the search, so an index would not have removed it.

## Consequences
- A repeated vector call takes ~4 ms instead of ~450 ms; the first call after another connection commits
  pays the record filter (~165 ms median), the first after a start ~0.5 s.
- hundreds of MB of resident RAM in app.py; dead rows stay until a restart or an epoch change (never scored).
- `rag.py` writes `ask_log` per question, which invalidates the memo, so each new question pays the record
  filter once. That filter (a scan of `transcriptions`), not the cosine, is now the slow part.

## Invariants created
- `chunks.id` stays AUTOINCREMENT and a chunk's embedding is never updated in place: a re-embed deletes and
  re-inserts. The cache relies on an id->vector pair never going stale.
- Every vector filter is expressed in the SQL that returns allowed chunk ids; the cache scores only those.

## Revisit when
- p95 of `retrieval._vector_search` exceeds 100 ms for a reason an index would fix (the cosine part, not the
  record filter) - ROADMAP N18; or the archive nears ~10^6 chunks; or multivector (ColBERT-style) retrieval
  becomes a goal (LanceDB supports it).
