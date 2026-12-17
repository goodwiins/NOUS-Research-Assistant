# Database and data-system references

Dated decision and status records for the data systems. Current state (2026-10-17): PostgreSQL (RDS on AWS) is the application database, retrieval is PostgreSQL full-text search, DO KB is flag-off, Qdrant is removed. `ADR-qdrant-dense-leg.md` and `QDRANT_REMOVAL_STATUS.md` are dated decision/status records, not live design. Check the current engineering operational notes before selecting a database, storage provider or deployment target.

The older schema designs, connection guides and knowledge-graph setup guides were moved to the [archived database references](../archive/database/README.md) on 2026-11-29.

[Documentation home](../README.md) · [Current engineering contracts](../engineering/README.md)

## Documents

| File | Subject |
| --- | --- |
| [ADR-qdrant-dense-leg.md](ADR-qdrant-dense-leg.md) | ADR: Qdrant dense leg + /vectors API — remove, don't rebuild |
| [QDRANT_REMOVAL_STATUS.md](QDRANT_REMOVAL_STATUS.md) | Qdrant Removal — Migration Status |
