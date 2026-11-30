# Archived performance guides

Optimization guides and implementation reports retired from `docs/performance/` on 2026-11-29. They tune a Qdrant vector store that is removed, use `npm` where the frontend uses `pnpm`, and cite `RAG_system/rag` paths and performance modules that no longer exist. Their measurements belong to their own workload and revision and do not describe present latency or throughput. Their text is preserved unchanged as history. Do not follow their commands; use the [current engineering contracts](../../engineering/README.md).

[Archive home](../README.md) · [Documentation home](../../README.md)

## Documents

| File | Subject | Why archived |
| --- | --- | --- |
| [PERFORMANCE_OPTIMIZATION_GUIDE.md](PERFORMANCE_OPTIMIZATION_GUIDE.md) | Comprehensive performance optimization guide | Tunes Qdrant with `qdrant_client`; `RAG_system/rag` paths |
| [PHASE12_IMPLEMENTATION.md](PHASE12_IMPLEMENTATION.md) | Phase 12 performance optimization implementation | Sets `QDRANT_URL=http://localhost:6333` and uses `npm ci`; cites `backend/src/performance/automated_optimization.py`, which does not exist |
| [optimization-guides.md](optimization-guides.md) | Performance optimization guides | Has a Qdrant optimization section and lists Qdrant as the vector store; Qdrant is removed |
