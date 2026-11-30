# Archived architecture references

Architecture references retired from [`docs/architecture/`](../../architecture/README.md) on 2026-11-29. Both describe an earlier infrastructure generation with standalone services and a Qdrant vector store, and both give setup or layout instructions that no longer apply. The remaining design references stay in `docs/architecture/`. Their text is preserved unchanged as history. Do not follow their commands; use the [repository code map](../../CODEMAPS/REPO.md) and the [current engineering contracts](../../engineering/README.md).

[Archive home](../README.md) · [Documentation home](../../README.md)

## Documents

| File | Subject | Why archived |
| --- | --- | --- |
| [COMPREHENSIVE_KNOWLEDGE_GRAPH_BACKEND_ARCHITECTURE_COMPLETE.md](COMPREHENSIVE_KNOWLEDGE_GRAPH_BACKEND_ARCHITECTURE_COMPLETE.md) | Complete knowledge graph backend service architecture | Its compose block sets `QDRANT_URL=http://qdrant:6333` and depends on a `qdrant` service |
| [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) | RAG system project structure | Shows a `RAG_system/` root tree with a Qdrant vector search service; the current layout is in `docs/CODEMAPS/REPO.md` |
