"""The PubMed single-record route must never forward an efetch ID list."""

from unittest.mock import patch

import pytest
from fastapi import HTTPException

from src.api.connectors.router import fetch_record


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("record_id", ["1,2", "abc", "1" * 21, "１２３"])
async def test_pubmed_route_rejects_invalid_id_before_connector_lookup(
    record_id: str,
) -> None:
    with (
        patch("src.api.connectors.router.connector_registry.get") as lookup,
        patch(
            "src.api.connectors.router.require_expensive_work_admission"
        ) as admission,
    ):
        with pytest.raises(HTTPException) as error:
            await fetch_record("pubmed", record_id)

    assert error.value.status_code == 422
    assert error.value.detail == "Expected one numeric PubMed ID"
    lookup.assert_not_called()
    admission.assert_not_awaited()
