# DigitalOcean Knowledge Base integration

This package has two halves. The DigitalOcean-only half is an optional retrieval backend: one DigitalOcean Knowledge Base per organization, provisioned lazily on first ingest. It is dormant on purpose: gated by `DO_KB_ENABLED` (default `False` in `backend/src/core/config.py`), off in the live dev deployment (`infrastructure/helm/knowledge-graph-analytics/values-aws.yaml` sets it to `"false"`), and kept by owner decision (GOO-582). The shared read half is live: when `BEDROCK_KB_ID` is set, as it is in `values-aws.yaml`, it sends every KB read to the shared AWS Bedrock knowledge base (`backend/src/services/bedrock_retrieval.py`). When a KB read misses, callers fall back to PostgreSQL search (`backend/src/services/search/`). Qdrant is fully removed; the package docstring in `__init__.py` still says the integration "replaces Qdrant", which is historical wording.

## Files

### Shared read half (live)

Used by the agent RAG node (`_try_primary_do_kb_read` in `backend/src/services/agent/_nodes_rag.py`) and the `do_kb_retrieve` tool (`backend/src/services/agent/tools_impl.py`).

| File | Purpose |
| --- | --- |
| `retrieval.py` | Shared retrieve orchestration; routes to Bedrock when `BEDROCK_KB_ID` is set, otherwise to the DigitalOcean client, and maps outcomes (including 404 versus transient errors) onto each caller's contract. |
| `resolve.py` | Maps returned chunks back to documents. |
| `postprocess.py` | Pure sanitation of retrieved chunks at the model boundary. |
| `rerank.py` | Cohere re-scoring of retrieved chunks. |
| `models.py` | Pydantic models. The Bedrock branch of `retrieval.py` builds its result from `Chunk` and `RetrieveResult`; `KnowledgeBase`, `DataSource` and `IndexingJob` serve only the DigitalOcean half. |

### DigitalOcean-only half (dormant)

| File | Purpose |
| --- | --- |
| `client.py` | Async HTTP client for the DigitalOcean Knowledge Base / GradientAI API (`DOKnowledgeBaseError` on failure). |
| `provisioner.py` | Lazy, idempotent KB provisioning per organization. |
| `ingest.py` | Pushes existing `Document` rows into the organization's KB. |
| `pre_flight.py` | Forces text extraction for large or complex PDFs before sync (`DO_KB_FORCE_TEXT_PDF_PAGES`, `DO_KB_FORCE_TEXT_PDF_SIZE_MB`). |
| `backfill.py`, `backfill_model.py` | Backfill every existing document into its organization's KB; progress in `do_kb_backfill_progress`. |

The package `__init__.py` imports every module, so the dormant half is still imported at runtime; it does nothing while `DO_KB_ENABLED` is off.

## Configuration

All settings are `DO_KB_*` fields in `Settings`, plus `DO_API_TOKEN`. When `DO_KB_ENABLED` is true, the API token, `DO_KB_REGION`, `DO_KB_PROJECT_ID` and `DO_KB_EMBEDDING_MODEL_UUID` are required and startup validation fails without them. `DO_KB_PRIMARY_READ` (DO KB serves agent RAG reads) also defaults to `False`.

The Bedrock read path still reads three of these settings, so they are not DigitalOcean-only: `DO_KB_DEFAULT_TOP_K` (the tool's default result count), `DO_KB_RETRIEVE_TIMEOUT_SECONDS` (the retrieve timeout, 3 s, separate from the general request timeout) and `AGENT_DOKB_COHERE_RERANK` (Cohere re-scoring, `"true"` in `values-aws.yaml`). The read gates `DO_KB_PRIMARY_READ` (RAG node) and `DO_KB_ENABLED` (tool) are each OR-ed with "`BEDROCK_KB_ID` is set", so Bedrock reads run with both flags off.

## Shared columns

`backend/src/services/bedrock_sync.py` writes `documents.do_kb_sync_status` and `do_kb_indexed_at`, so these columns are shared with the Bedrock write path. The other `do_kb_*` columns (`organizations.do_kb_uuid`, `do_kb_provisioned_at`; `documents.do_kb_data_source_uuid`, `do_kb_index_status`) belong to the DigitalOcean half.

## Dormant backend

Re-enabling the DigitalOcean backend is a planned migration (object storage, ingest and backfill), not a flag flip. The code is the reference: `ingest.py`, `backfill.py` and the `_validate_do_kb_required_fields` validator in `config.py`.

## Rules

- Every path stays organization scoped: the KB is resolved from the caller's organization (or, with Bedrock, from `BEDROCK_KB_ID`), never from a client-supplied id, and Bedrock reads filter the shared KB on the caller's `organization_id`.
- Callers treat any non-success as a miss and fall back to PostgreSQL search; only `asyncio.TimeoutError` and `DOKnowledgeBaseError` are handled inside `retrieval.py`.
- Sync helpers are idempotent, gated by the flag, and must not raise into the ingest pipeline.
- Historical status of the Qdrant to DO KB cutover is recorded in `docs/database/QDRANT_REMOVAL_STATUS.md` (a dated record, not current state).
