"""
Unit tests for StanceClassifier service
"""

import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from src.services.evidence.cache import EvidenceCacheService
from src.services.evidence.stance_classifier import (
    BatchClassificationLimitError,
    BatchClassificationTimeoutError,
    StanceClassificationResult,
    StanceClassifier,
)


@pytest.fixture
def mock_cache_service():
    """Mock cache service"""
    cache = Mock(spec=EvidenceCacheService)
    cache.get_stance_classification = AsyncMock(return_value=None)
    cache.set_stance_classification = AsyncMock(return_value=True)
    return cache


@pytest.fixture
def stance_classifier(mock_cache_service):
    """StanceClassifier instance with mocked cache"""
    return StanceClassifier(cache_service=mock_cache_service)


@pytest.fixture
def sample_claim():
    """Sample claim for testing"""
    return "Vitamin D supplementation reduces COVID-19 severity"


@pytest.fixture
def sample_supporting_excerpt():
    """Sample excerpt that supports the claim"""
    return "Our meta-analysis found that vitamin D supplementation significantly reduced ICU admission rates and mortality in COVID-19 patients (p<0.001)."


@pytest.fixture
def sample_opposing_excerpt():
    """Sample excerpt that opposes the claim"""
    return "No significant difference was observed in COVID-19 outcomes between patients receiving vitamin D supplementation and controls (p=0.45)."


@pytest.fixture
def sample_neutral_excerpt():
    """Sample excerpt that is neutral"""
    return "Vitamin D levels were measured in all participants at baseline. The supplementation group received 1000 IU daily."


async def test_classification_discards_ungrounded_quotation(stance_classifier):
    stance_classifier._classify_with_fallback = AsyncMock(
        return_value=StanceClassificationResult(
            stance="supporting",
            confidence=0.9,
            justification_excerpt="words absent from the document",
            model_version=stance_classifier.primary_model,
        )
    )

    result = await stance_classifier.classify_stance(
        "claim", "hash", uuid4(), "actual grounded source text", "content-hash"
    )

    assert result is None


async def test_classification_accepts_whitespace_normalized_quote(stance_classifier):
    stance_classifier._classify_with_fallback = AsyncMock(
        return_value=StanceClassificationResult(
            stance="supporting",
            confidence=0.9,
            justification_excerpt="actual grounded source text",
            model_version=stance_classifier.primary_model,
        )
    )

    result = await stance_classifier.classify_stance(
        "claim",
        "hash",
        uuid4(),
        "actual\n grounded   source text",
        "content-hash",
    )

    assert result is not None
    assert result["source_content_hash"] == "content-hash"


async def test_classification_ignores_ungrounded_cached_quotation(
    stance_classifier, mock_cache_service
):
    source_id = uuid4()
    source_excerpt = "current grounded source text"
    cached_result = {
        "source_id": str(source_id),
        "stance": "supporting",
        "confidence": 0.9,
        "justification_excerpt": "quotation from an older source revision",
        "model_version": stance_classifier.primary_model,
        "classifier_version": stance_classifier.classifier_version,
        "source_content_hash": "old-content-hash",
    }
    mock_cache_service.get_stance_classification.return_value = cached_result
    stance_classifier._classify_with_fallback = AsyncMock(
        return_value=StanceClassificationResult(
            stance="supporting",
            confidence=0.8,
            justification_excerpt=source_excerpt,
            model_version=stance_classifier.primary_model,
        )
    )

    result = await stance_classifier.classify_stance(
        "claim", "hash", source_id, source_excerpt, "current-content-hash"
    )

    assert result is not None
    assert result["justification_excerpt"] == source_excerpt
    stance_classifier._classify_with_fallback.assert_awaited_once_with(
        "claim", source_excerpt
    )


class TestStanceClassificationResult:
    """Test StanceClassificationResult model"""

    def test_valid_result(self):
        """Test valid result creation"""
        result = StanceClassificationResult(
            stance="supporting",
            confidence=0.85,
            justification_excerpt="Test excerpt",
            model_version="gpt-4o-mini-2024-07-18",
        )

        assert result.stance == "supporting"
        assert result.confidence == 0.85
        assert result.justification_excerpt == "Test excerpt"
        assert result.model_version == "gpt-4o-mini-2024-07-18"

    def test_validation_error_invalid_confidence(self):
        """Test validation error for invalid confidence"""
        with pytest.raises(Exception):  # Pydantic validation error
            StanceClassificationResult(
                stance="supporting",
                confidence=1.5,  # Invalid confidence
                justification_excerpt="Test",
                model_version="gpt-4o-mini-2024-07-18",
            )

    def test_model_version_is_required_for_honest_provenance(self):
        with pytest.raises(Exception):
            StanceClassificationResult(
                stance="supporting",
                confidence=0.85,
                justification_excerpt="Test excerpt",
            )


class TestStanceClassifier:
    """Test StanceClassifier service"""

    def test_batch_limit_validator_rejects_requests_over_limit(self, stance_classifier):
        """The shared synchronous validator enforces the configured source limit."""
        with pytest.raises(
            BatchClassificationLimitError,
            match="Maximum 100 sources allowed per batch classification request",
        ):
            stance_classifier.validate_batch_size(101)

    def test_build_classification_prompt(
        self, stance_classifier, sample_claim, sample_supporting_excerpt
    ):
        """Test prompt building"""
        prompt = stance_classifier._build_classification_prompt(
            sample_claim, sample_supporting_excerpt
        )

        assert sample_claim in prompt
        assert sample_supporting_excerpt in prompt
        assert "supporting" in prompt
        assert "opposing" in prompt
        assert "neutral" in prompt
        assert "not_addressed" in prompt
        assert "JSON" in prompt

    def test_generate_cache_key(self, stance_classifier):
        """Test cache key generation"""
        claim_hash = "abc123"
        source_id = str(uuid4())
        excerpt_hash = "def456"

        key = stance_classifier._generate_cache_key(claim_hash, source_id, excerpt_hash)

        assert claim_hash in key
        assert source_id in key
        assert excerpt_hash in key
        assert stance_classifier.classifier_version in key
        assert key.startswith("stance:")

    def test_classifier_version_is_deterministic_and_changes_with_configuration(
        self, stance_classifier
    ):
        original = stance_classifier.classifier_version
        assert original == stance_classifier.classifier_version
        assert len(original) == 50
        assert len(original.rsplit("-", 1)[-1]) == 29

        stance_classifier.primary_model = "gpt-5-mini-2025-01-01"
        assert stance_classifier.classifier_version != original

        stance_classifier.primary_model = "gpt-4o-mini-2024-07-18"
        stance_classifier.fallback_confidence_threshold = 0.9
        assert stance_classifier.classifier_version != original

    def test_model_names_with_different_families_do_not_share_stance_keys(
        self, stance_classifier
    ):
        first = stance_classifier._generate_cache_key("claim", "source", "excerpt")
        stance_classifier.primary_model = "gpt-5-mini-2025-01-01"
        second = stance_classifier._generate_cache_key("claim", "source", "excerpt")
        assert first != second

    @patch("src.services.evidence.stance_classifier.openai")
    async def test_classify_with_openai_success(
        self, mock_openai, stance_classifier, sample_claim, sample_supporting_excerpt
    ):
        """Test successful OpenAI classification"""
        # Mock OpenAI response
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = json.dumps(
            {
                "stance": "supporting",
                "confidence": 0.92,
                "justification_excerpt": sample_supporting_excerpt,
            }
        )

        mock_client = AsyncMock()
        mock_client.chat.completions.create.return_value = mock_response
        mock_openai.AsyncOpenAI.return_value = mock_client

        with patch("src.services.evidence.stance_classifier.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-key"

            result = await stance_classifier._classify_with_openai(
                sample_claim, sample_supporting_excerpt, "gpt-4o-mini"
            )

        assert result is not None
        assert result.stance == "supporting"
        assert result.confidence == 0.92
        assert "meta-analysis" in result.justification_excerpt
        assert result.model_version == "gpt-4o-mini"

    async def test_selected_fallback_retains_fallback_model(self, stance_classifier):
        primary = StanceClassificationResult(
            stance="supporting",
            confidence=0.4,
            justification_excerpt="grounded source",
            model_version=stance_classifier.primary_model,
        )
        fallback = StanceClassificationResult(
            stance="supporting",
            confidence=0.95,
            justification_excerpt="grounded source",
            model_version=stance_classifier.fallback_model,
        )
        stance_classifier._classify_with_openai = AsyncMock(
            side_effect=[primary, fallback]
        )

        result = await stance_classifier._classify_with_fallback(
            "claim", "grounded source"
        )

        assert result is fallback
        assert result.model_version == stance_classifier.fallback_model

    @patch("src.services.evidence.stance_classifier.openai")
    async def test_classify_with_openai_invalid_json(
        self, mock_openai, stance_classifier, sample_claim, sample_supporting_excerpt
    ):
        """Test OpenAI with invalid JSON response"""
        # Mock invalid JSON response
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = "Invalid JSON response"

        mock_client = AsyncMock()
        mock_client.chat.completions.create.return_value = mock_response
        mock_openai.AsyncOpenAI.return_value = mock_client

        with patch("src.services.evidence.stance_classifier.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-key"

            result = await stance_classifier._classify_with_openai(
                sample_claim, sample_supporting_excerpt, "gpt-4o-mini"
            )

        assert result is None

    @patch("src.services.evidence.stance_classifier.openai")
    async def test_classify_with_openai_missing_fields(
        self, mock_openai, stance_classifier, sample_claim, sample_supporting_excerpt
    ):
        """Test OpenAI with missing required fields"""
        # Mock response missing confidence field
        mock_response = Mock()
        mock_response.choices = [Mock()]
        mock_response.choices[0].message.content = json.dumps(
            {
                "stance": "supporting",
                "justification_excerpt": "test",
                # Missing confidence field
            }
        )

        mock_client = AsyncMock()
        mock_client.chat.completions.create.return_value = mock_response
        mock_openai.AsyncOpenAI.return_value = mock_client

        with patch("src.services.evidence.stance_classifier.settings") as mock_settings:
            mock_settings.OPENAI_API_KEY = "test-key"

            result = await stance_classifier._classify_with_openai(
                sample_claim, sample_supporting_excerpt, "gpt-4o-mini"
            )

        assert result is None

    async def test_classify_stance_with_cache_hit(
        self, stance_classifier, sample_claim, mock_cache_service
    ):
        """Test classification with cache hit"""
        claim_hash = "test_hash"
        source_id = uuid4()
        excerpt = sample_claim
        source_content_hash = "current-content-hash"

        # Mock cache hit
        cached_result = {
            "source_id": str(source_id),
            "stance": "supporting",
            "confidence": 0.85,
            "justification_excerpt": excerpt,
            "model_version": "gpt-4o-mini-2024-07-18",
            "classifier_version": stance_classifier.classifier_version,
            "source_content_hash": "stale-content-hash",
        }
        mock_cache_service.get_stance_classification.return_value = cached_result

        result = await stance_classifier.classify_stance(
            sample_claim,
            claim_hash,
            source_id,
            excerpt,
            source_content_hash,
        )

        assert result == {
            **cached_result,
            "source_content_hash": source_content_hash,
        }
        assert result is not cached_result
        mock_cache_service.get_stance_classification.assert_called_once()
        cache_key = mock_cache_service.get_stance_classification.call_args[0][0]
        expected_excerpt_hash = hashlib.sha256(excerpt.encode("utf-8")).hexdigest()[:16]
        assert expected_excerpt_hash in cache_key
        mock_cache_service.set_stance_classification.assert_not_called()

    async def test_classify_stance_rejects_legacy_cached_provenance(
        self, stance_classifier, sample_claim, mock_cache_service
    ):
        source_id = uuid4()
        mock_cache_service.get_stance_classification.return_value = {
            "source_id": str(source_id),
            "stance": "supporting",
            "confidence": 0.85,
            "justification_excerpt": sample_claim,
            "model_version": stance_classifier.primary_model,
            "source_content_hash": "legacy-content-hash",
        }
        stance_classifier._classify_with_fallback = AsyncMock(
            return_value=StanceClassificationResult(
                stance="supporting",
                confidence=0.9,
                justification_excerpt=sample_claim,
                model_version=stance_classifier.primary_model,
            )
        )

        result = await stance_classifier.classify_stance(
            sample_claim,
            "claim-hash",
            source_id,
            sample_claim,
            "current-content-hash",
        )

        assert result is not None
        stance_classifier._classify_with_fallback.assert_awaited_once()
        mock_cache_service.set_stance_classification.assert_awaited_once()

    @patch(
        "src.services.evidence.stance_classifier.StanceClassifier._classify_with_fallback"
    )
    async def test_classify_stance_with_cache_miss(
        self, mock_classify, stance_classifier, sample_claim, mock_cache_service
    ):
        """Test classification with cache miss"""
        claim_hash = "test_hash"
        source_id = uuid4()
        excerpt = sample_claim

        # Mock cache miss
        mock_cache_service.get_stance_classification.return_value = None

        # Mock successful classification
        mock_result = StanceClassificationResult(
            stance="supporting",
            confidence=0.90,
            justification_excerpt=excerpt,
            model_version=stance_classifier.primary_model,
        )
        mock_classify.return_value = mock_result

        result = await stance_classifier.classify_stance(
            sample_claim, claim_hash, source_id, excerpt, "source-content-hash"
        )

        assert result["stance"] == "supporting"
        assert result["confidence"] == 0.90
        assert result["source_id"] == str(source_id)
        assert result["source_content_hash"] == "source-content-hash"
        assert result["model_version"] == stance_classifier.primary_model
        assert result["classifier_version"] == stance_classifier.classifier_version
        mock_cache_service.get_stance_classification.assert_called_once()
        mock_cache_service.set_stance_classification.assert_called_once()

    @patch("src.services.evidence.stance_classifier.StanceClassifier.classify_stance")
    async def test_classify_sources_batch(
        self, mock_classify, stance_classifier, sample_claim
    ):
        """Test batch classification"""
        sources = [
            {"source_id": uuid4(), "excerpt": "excerpt 1", "content_hash": "hash 1"},
            {"source_id": uuid4(), "excerpt": "excerpt 2", "content_hash": "hash 2"},
        ]

        # Mock individual classifications
        mock_classify.side_effect = [
            {"stance": "supporting", "confidence": 0.85},
            {"stance": "opposing", "confidence": 0.80},
        ]

        results = await stance_classifier.classify_sources_batch(
            sample_claim, "test_hash", sources
        )

        assert len(results) == 2
        assert results[0]["stance"] == "supporting"
        assert results[1]["stance"] == "opposing"
        assert mock_classify.call_count == 2
        assert mock_classify.call_args_list[0].kwargs["source_content_hash"] == "hash 1"
        assert mock_classify.call_args_list[1].kwargs["source_content_hash"] == "hash 2"

    @patch("src.services.evidence.stance_classifier.StanceClassifier.classify_stance")
    async def test_classify_sources_batch_with_failures(
        self, mock_classify, stance_classifier, sample_claim
    ):
        """Test batch classification with some failures"""
        sources = [
            {"source_id": uuid4(), "excerpt": "excerpt 1", "content_hash": "hash 1"},
            {"source_id": uuid4(), "excerpt": "excerpt 2", "content_hash": "hash 2"},
        ]

        # Mock one success, one failure
        mock_classify.side_effect = [
            {"stance": "supporting", "confidence": 0.85},
            Exception("Classification failed"),
        ]

        results = await stance_classifier.classify_sources_batch(
            sample_claim, "test_hash", sources
        )

        assert len(results) == 2
        assert results[0]["stance"] == "supporting"
        assert results[1] is None  # Failed classification

    async def test_classify_sources_batch_limit_enforced(
        self, stance_classifier, sample_claim
    ):
        """Batch should reject requests over configured source limit."""
        stance_classifier.max_batch_sources = 1
        sources = [
            {
                "source_id": uuid4(),
                "excerpt": "excerpt 1",
                "content_hash": "hash 1",
            },
            {
                "source_id": uuid4(),
                "excerpt": "excerpt 2",
                "content_hash": "hash 2",
            },
        ]

        with pytest.raises(BatchClassificationLimitError):
            await stance_classifier.classify_sources_batch(
                sample_claim, "test_hash", sources
            )

    async def test_classify_sources_batch_timeout_enforced(
        self, stance_classifier, sample_claim
    ):
        """Batch should fail with timeout when processing exceeds configured total timeout."""
        stance_classifier.batch_timeout_seconds = 0.01

        async def slow_classify(*args, **kwargs):
            await asyncio.sleep(0.05)
            return {"stance": "supporting", "confidence": 0.9}

        sources = [
            {"source_id": uuid4(), "excerpt": "excerpt 1", "content_hash": "hash 1"}
        ]

        with patch.object(
            stance_classifier, "classify_stance", side_effect=slow_classify
        ):
            with pytest.raises(BatchClassificationTimeoutError):
                await stance_classifier.classify_sources_batch(
                    sample_claim, "test_hash", sources
                )


@pytest.mark.parametrize(
    ("stance", "accepted"),
    [("not_addressed", True), ("supporting", False), ("neutral", False)],
)
async def test_blank_justification_is_valid_only_for_not_addressed(
    stance_classifier, stance, accepted
):
    stance_classifier._classify_with_fallback = AsyncMock(
        return_value=StanceClassificationResult(
            stance=stance,
            confidence=0.9,
            justification_excerpt="",
            model_version=stance_classifier.primary_model,
        )
    )

    result = await stance_classifier.classify_stance(
        "claim", "hash", uuid4(), "unrelated source text", "content-hash"
    )

    assert (result is not None) is accepted
    if accepted:
        assert result["stance"] == "not_addressed"


async def test_batch_classification_bounds_concurrent_provider_calls(
    stance_classifier,
):
    stance_classifier.max_concurrent_classifications = 3
    in_flight = 0
    peak = 0

    async def _classify(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {"source_id": str(kwargs["source_id"]), "stance": "neutral"}

    stance_classifier.classify_stance = _classify
    sources = [
        {"source_id": uuid4(), "excerpt": f"excerpt {i}", "content_hash": f"h{i}"}
        for i in range(10)
    ]

    results = await stance_classifier.classify_sources_batch("claim", "hash", sources)

    assert len(results) == 10
    assert all(result is not None for result in results)
    assert peak == 3


async def test_batch_deadline_covers_25_sources_at_four_concurrent_calls(
    stance_classifier,
):
    """Seven waves must fit a primary plus fallback deadline per source."""
    observed_deadlines = []

    async def capture_deadline(awaitable, *, timeout):
        observed_deadlines.append(timeout)
        return await awaitable

    stance_classifier.classify_stance = AsyncMock(return_value=None)
    sources = [
        {"source_id": uuid4(), "excerpt": "excerpt", "content_hash": "hash"}
        for _ in range(25)
    ]

    with patch(
        "src.services.evidence.stance_classifier.asyncio.wait_for",
        side_effect=capture_deadline,
    ):
        await stance_classifier.classify_sources_batch("claim", "hash", sources)

    assert len(observed_deadlines) == 1
    assert 245 <= observed_deadlines[0] <= 300
