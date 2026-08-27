"""Entity-mapping and translation-source wiring of the /optimize adapters."""

from __future__ import annotations

from omniquery.adapters.web.app import (
    _optimize_request_of,
    _optimize_response_of,
    _optimize_sse_payload,
)
from omniquery.adapters.web.schemas import EntityMappingModel, OptimizeRequest
from omniquery.domain.entities.optimization import (
    EntityMapping,
    OptimizationResult,
    TranslationSource,
)

_URL = "postgresql+asyncpg://u:p@h/db"


def test_request_maps_entity_mappings_to_domain():
    req = OptimizeRequest(
        query="FROM Order o",
        language="hql",
        connection_url=_URL,
        entity_mappings=[
            EntityMappingModel(
                entity="Order",
                table="purchase_orders",
                properties={"customerId": "cust_id"},
            )
        ],
    )
    domain = _optimize_request_of(req, _URL)
    assert domain.entity_mappings == (
        EntityMapping(
            entity="Order",
            table="purchase_orders",
            properties=(("customerId", "cust_id"),),
        ),
    )


def test_request_defaults_to_no_mappings():
    req = OptimizeRequest(query="SELECT 1", connection_url=_URL)
    assert _optimize_request_of(req, _URL).entity_mappings == ()


def test_response_carries_translation_source():
    result = OptimizationResult(original_query="FROM Order o")
    result.original_sql = "SELECT * FROM purchase_orders"
    result.optimized_sql = result.original_sql
    result.translation_source = TranslationSource.LLM
    payload = _optimize_response_of(result)
    assert payload.translation_source == "llm"

    result.translation_source = TranslationSource.NONE
    assert _optimize_response_of(result).translation_source == "none"


def test_translated_sse_event_includes_translation_source():
    result = OptimizationResult(original_query="FROM Order o")
    result.original_sql = "SELECT * FROM purchase_orders"
    result.translation_source = TranslationSource.LLM
    payload = _optimize_sse_payload("translated", result)
    assert payload == {
        "original_sql": "SELECT * FROM purchase_orders",
        "translation_source": "llm",
    }
