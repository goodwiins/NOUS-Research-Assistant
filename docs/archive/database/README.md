# Archived database references

Schema designs, connection guides and knowledge-graph setup guides retired from [`docs/database/`](../../database/README.md) on 2026-11-29. They were written for earlier infrastructure generations: a local Docker Compose stack with Qdrant, Neo4j and Redis, DigitalOcean-era storage, and standalone SQL migrations that the Alembic chain in `backend/alembic/` replaced. Many of the commands, connection strings and files they cite no longer apply or no longer exist. Their text is preserved unchanged as history. Do not follow their commands; use [current engineering contracts](../../engineering/README.md) and the dated records that remain in [`docs/database/`](../../database/README.md).

[Archive home](../README.md) · [Documentation home](../../README.md)

## Documents

| File | Subject | Why archived |
| --- | --- | --- |
| [06_analytics_dashboard_implementation.md](06_analytics_dashboard_implementation.md) | Phase 6 database implementation for the analytics dashboard | Cites `database/deployment/deploy_analytics_dashboard.sql`, which does not exist; its tables (`analytics_cache`, `entity_analytics_optimized`) have no Alembic migration |
| [AUTO_KNOWLEDGE_GRAPH_INTEGRATION.md](AUTO_KNOWLEDGE_GRAPH_INTEGRATION.md) | Automatic knowledge graph integration for document uploads | Cites `backend/src/services/multimodal_processing_service.py`, which does not exist; its banner notes Qdrant is removed |
| [COMPLETE_KNOWLEDGE_GRAPH_SETUP.md](COMPLETE_KNOWLEDGE_GRAPH_SETUP.md) | Knowledge graph setup completion note | Cites `src/services/multimodal_processing_service.py`, which does not exist; its banner notes Qdrant is removed |
| [CORRECTED_KNOWLEDGE_GRAPH_ARCHITECTURE.md](CORRECTED_KNOWLEDGE_GRAPH_ARCHITECTURE.md) | Corrected knowledge graph database architecture | Designs Qdrant collections; Qdrant is removed |
| [DATABASE_CONNECTION_GUIDE.md](DATABASE_CONNECTION_GUIDE.md) | PostgreSQL connection guide | Connects to a local Docker `ragdb` database with a sample password; the application database is RDS on AWS |
| [DATABASE_DOCUMENTATION.md](DATABASE_DOCUMENTATION.md) | Database documentation for the multimodal RAG system | Cites `database/init/01_schema.sql` and `database/health_checks.py`, which do not exist; describes the DigitalOcean Knowledge Base |
| [DATABASE_SUMMARY.md](DATABASE_SUMMARY.md) | Database connection summary | Gives Qdrant connection details and a sample Qdrant API key; Qdrant is removed |
| [DOCUMENT_UPLOAD_DATABASE_DESIGN.md](DOCUMENT_UPLOAD_DATABASE_DESIGN.md) | Document upload database schema design | Cites `database/migrations/006_document_upload_schema.sql`, which does not exist; has a Qdrant vector database section |
| [FIX_POSTGRESQL_WARNINGS.md](FIX_POSTGRESQL_WARNINGS.md) | Fix PostgreSQL connection warnings | Sets `QDRANT_URL=http://localhost:6333`; Qdrant is removed |
| [KNOWLEDGE_GRAPH_ARCHITECTURE_SUMMARY.md](KNOWLEDGE_GRAPH_ARCHITECTURE_SUMMARY.md) | Knowledge graph architecture correction summary | Designs Qdrant vector collections and cites `database/migrations/005_correct_knowledge_graph_architecture.sql`, which does not exist |
| [KNOWLEDGE_GRAPH_GUIDE.md](KNOWLEDGE_GRAPH_GUIDE.md) | Knowledge graph storage guide | Imports `src.services.knowledge_graph_service`, which does not exist; uses a local Neo4j browser at `localhost:7474` |
| [KNOWLEDGE_GRAPH_IMPLEMENTATION_SUMMARY.md](KNOWLEDGE_GRAPH_IMPLEMENTATION_SUMMARY.md) | Knowledge graph implementation summary | Initializes Qdrant collections with `scripts/init-qdrant-collections.sh`, which does not exist; cites `database/init_knowledge_graph_db.sql`, which does not exist |
| [KNOWLEDGE_GRAPH_PERFORMANCE_OPTIMIZATION.md](KNOWLEDGE_GRAPH_PERFORMANCE_OPTIMIZATION.md) | Knowledge graph performance optimization guide | Tunes Qdrant with a `QdrantClient` at `localhost:6333`; Qdrant is removed |
| [KNOWLEDGE_GRAPH_QUICK_START.md](KNOWLEDGE_GRAPH_QUICK_START.md) | Knowledge graph quick start | Runs scripts inside a `rag-backend-1` Docker container; its banner notes Qdrant is removed |
| [KNOWLEDGE_GRAPH_STARTUP_GUIDE.md](KNOWLEDGE_GRAPH_STARTUP_GUIDE.md) | Knowledge graph system startup guide | `cd …/RAG_system/rag` paths; initializes Qdrant collections on port 6333; `docker-compose.graph-services-corrected.yml` does not exist |
| [NEO4J_CONNECTION_GUIDE.md](NEO4J_CONNECTION_GUIDE.md) | Neo4j connection guide | Connects to a local Docker Neo4j at `localhost:7687` with a sample password |
| [README_DATABASE_SETUP.md](README_DATABASE_SETUP.md) | Database setup guide | Cites `database/init/01_schema.sql`, which does not exist; configures DigitalOcean Spaces storage |
| [SUPABASE_INTEGRATION.md](SUPABASE_INTEGRATION.md) | Supabase integration guide | `cd /path/to/RAG_system` paths; lists Qdrant in the stack; cites `frontend/src/lib/supabase.ts`, which does not exist |
| [ai_qa_system_design.md](ai_qa_system_design.md) | Document Q&A system database design | Its tables (`document_conversations`, `conversation_messages`) have no Alembic migration |
| [analytics-migration-strategy.md](analytics-migration-strategy.md) | Analytics dashboard migration strategy | Backs up and restores a local `rag_system` database with `pg_dump -h localhost`; its banner notes Qdrant is removed |
| [database-architecture-summary.md](database-architecture-summary.md) | Database architecture summary | Designs Qdrant vector collections; cites `backend/src/migrations/001_create_core_tables.sql`, which does not exist |
| [database-schema-design.md](database-schema-design.md) | Database schema design | Designs Qdrant vector collections; Qdrant is removed |
| [database_design_evaluation_analytics.md](database_design_evaluation_analytics.md) | Evaluation and analytics schema design | Assumes existing Qdrant vector storage; Qdrant is removed |
| [database_optimization_guide.md](database_optimization_guide.md) | Database optimization guide | Has a Qdrant optimizer section; Qdrant is removed |
| [knowledge-graph-analytics-schema.md](knowledge-graph-analytics-schema.md) | Knowledge graph analytics dashboard schema | Its tables (`entity_analytics`, `relationship_analytics`) have no Alembic migration |
| [migration_strategy_implementation.md](migration_strategy_implementation.md) | Migration strategy and implementation guide | Migrates from a Neo4j and Qdrant system with `qdrant_client`; cites `monitoring/alerting.py`, which does not exist |
| [qa_data_access_patterns.md](qa_data_access_patterns.md) | Document Q&A system data access patterns | Queries `document_conversations` and `conversation_messages`, which have no Alembic migration |
| [realtime_processing_api_guide.md](realtime_processing_api_guide.md) | Real-time document processing API guide | Cites `backend/src/services/realtime_status_service.py` and `backend/src/websocket/processing_manager.py`, which do not exist |
| [realtime_status_optimization_guide.md](realtime_status_optimization_guide.md) | Real-time status database optimization guide | Its own banner says the standalone SQL it describes was deleted; `database/deployment/realtime_status_rollback.sql` does not exist |
| [redis-data-structures.md](redis-data-structures.md) | Redis data structures design | Designs keys such as `ws_connections:{session_id}` that `backend/src/` does not use |
