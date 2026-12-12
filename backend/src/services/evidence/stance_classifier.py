"""
Stance Classification Service for Evidence Agreement Meter

Classifies source stances on claims using LLM with structured output
"""

import asyncio
import hashlib
import json
import logging
from typing import Dict, List, Optional
from uuid import UUID

import openai
from pydantic import BaseModel, Field

from ...core.config import settings
from .cache import EvidenceCacheService

logger = logging.getLogger(__name__)

_CLASSIFIER_IMPLEMENTATION = "stance-classifier-v2"
_PRIMARY_TIMEOUT_SECONDS = 15.0
_FALLBACK_TIMEOUT_SECONDS = 20.0
_MIN_BATCH_TIMEOUT_SECONDS = 60.0


def _fingerprint_classifier(
    primary_model: str, fallback_model: str, fallback_threshold: float
) -> str:
    """Return a deterministic namespace for one classifier pipeline config."""
    configuration = json.dumps(
        {
            "implementation": _CLASSIFIER_IMPLEMENTATION,
            "primary_model": primary_model,
            "fallback_model": fallback_model,
            "fallback_threshold": fallback_threshold,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    # Keep the readable implementation prefix while using the full 29 hex
    # characters that fit the existing 50-character model-version namespace.
    digest = hashlib.sha256(configuration.encode("utf-8")).hexdigest()[:29]
    return f"{_CLASSIFIER_IMPLEMENTATION}-{digest}"


def _normalize_grounding_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def _has_grounded_justification(
    source_excerpt: str, justification: object, stance: object = None
) -> bool:
    if not isinstance(justification, str):
        return False
    if not justification.strip():
        # A source that does not address the claim has nothing to quote.
        return stance == "not_addressed"
    return _normalize_grounding_text(justification) in _normalize_grounding_text(
        source_excerpt
    )


class StanceClassificationResult(BaseModel):
    """Result of stance classification"""

    stance: str
    confidence: float = Field(ge=0.0, le=1.0)
    justification_excerpt: str
    model_version: str


class BatchClassificationLimitError(ValueError):
    """Raised when batch classification input exceeds configured source count limits."""


class BatchClassificationTimeoutError(asyncio.TimeoutError):
    """Raised when batch classification exceeds configured total timeout."""


class StanceClassifier:
    """Service for classifying source stances on claims using LLM"""

    def __init__(self, cache_service: Optional[EvidenceCacheService] = None):
        self.cache_service = cache_service
        self.primary_model = "gpt-4o-mini-2024-07-18"
        self.fallback_model = "gpt-4o-2024-08-06"
        self.fallback_confidence_threshold = 0.85
        self.max_batch_sources = 100
        # None selects a deadline sized for the batch's provider-call waves.
        # Callers may set a shorter explicit deadline for bounded probes.
        self.batch_timeout_seconds: Optional[float] = None
        self.max_concurrent_classifications = 4

    @property
    def classifier_version(self) -> str:
        """Fingerprint the complete classifier pipeline configuration."""
        return _fingerprint_classifier(
            self.primary_model,
            self.fallback_model,
            self.fallback_confidence_threshold,
        )

    @property
    def model_version(self) -> str:
        """Compatibility alias for configuring the primary inference model.

        The persisted/cache namespace is exposed separately as
        :attr:`classifier_version`; this alias keeps older service callers able to
        change the primary model without creating a second source of truth.
        """
        return self.primary_model

    @model_version.setter
    def model_version(self, value: str) -> None:
        self.primary_model = value

    @property
    def fallback_threshold(self) -> float:
        """Compatibility alias for the single configured fallback threshold."""
        return self.fallback_confidence_threshold

    @fallback_threshold.setter
    def fallback_threshold(self, value: float) -> None:
        self.fallback_confidence_threshold = value

    def _build_classification_prompt(self, claim: str, source_excerpt: str) -> str:
        """Build the prompt for stance classification"""
        return f"""You are an expert research analyst tasked with determining a source's stance on a specific claim.

CLAIM TO EVALUATE:
{claim}

SOURCE EXCERPT:
{source_excerpt}

CLASSIFICATION RULES:
- supporting: Source explicitly or implicitly agrees with the claim
- opposing: Source explicitly or implicitly disagrees with the claim  
- neutral: Source discusses the topic but takes no clear position on the claim
- not_addressed: Source doesn't relate to or address the claim

INSTRUCTIONS:
1. Analyze how the source excerpt relates to the specific claim
2. Determine the source's stance using the rules above
3. Provide a confidence score (0.0-1.0) based on how clear the stance is
4. Extract the most relevant excerpt (max 200 chars) that justifies your classification

Respond with ONLY a valid JSON object in this exact format:
{{"stance": "supporting|opposing|neutral|not_addressed", "confidence": 0.85, "justification_excerpt": "relevant text excerpt"}}"""

    async def _classify_with_openai(
        self,
        claim: str,
        source_excerpt: str,
        model: str,
        timeout: float = _PRIMARY_TIMEOUT_SECONDS,
    ) -> Optional[StanceClassificationResult]:
        """Classify stance using OpenAI API with JSON mode"""
        try:
            if not settings.OPENAI_API_KEY:
                logger.warning("OpenAI API key not configured")
                return None

            client = openai.AsyncOpenAI(api_key=settings.OPENAI_API_KEY, max_retries=0)

            prompt = self._build_classification_prompt(claim, source_excerpt)

            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {
                            "role": "system",
                            "content": "You are a research analyst. Respond only with valid JSON.",
                        },
                        {
                            "role": "user",
                            "content": prompt,
                        },
                    ],
                    max_tokens=300,
                    temperature=0.1,  # Low temperature for consistency
                    response_format={"type": "json_object"},  # Enforce JSON output
                ),
                timeout=timeout,
            )

            if not response.choices or not response.choices[0].message.content:
                logger.warning(f"OpenAI returned empty response for model {model}")
                return None

            result_json = response.choices[0].message.content.strip()
            result_data = json.loads(result_json)

            # Validate required fields
            required_fields = ["stance", "confidence", "justification_excerpt"]
            for field in required_fields:
                if field not in result_data:
                    logger.warning(f"Missing required field {field} in OpenAI response")
                    return None

            # Validate stance value
            valid_stances = ["supporting", "opposing", "neutral", "not_addressed"]
            if result_data["stance"] not in valid_stances:
                logger.warning(f"Invalid stance value: {result_data['stance']}")
                return None

            # Validate confidence range
            confidence = float(result_data["confidence"])
            if not (0.0 <= confidence <= 1.0):
                logger.warning(f"Invalid confidence value: {confidence}")
                return None

            # Truncate justification if too long
            justification = str(result_data["justification_excerpt"])[:200]

            return StanceClassificationResult(
                stance=result_data["stance"],
                confidence=confidence,
                justification_excerpt=justification,
                model_version=model,
            )

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse JSON response from {model}: {e}")
            return None
        except asyncio.TimeoutError:
            logger.warning(f"Classification timed out for model {model}")
            return None
        except Exception as e:
            logger.error(f"Classification failed with {model}: {e}")
            return None

    async def _classify_with_fallback(
        self, claim: str, source_excerpt: str
    ) -> Optional[StanceClassificationResult]:
        """Classify with primary model, fallback to better model if confidence is low"""

        # Try primary model first
        result = await self._classify_with_openai(
            claim, source_excerpt, self.primary_model
        )

        # If confidence is low, retry with better model
        if result and result.confidence < self.fallback_confidence_threshold:
            logger.info(
                f"Low confidence ({result.confidence:.2f}), trying fallback model"
            )
            fallback_result = await self._classify_with_openai(
                claim,
                source_excerpt,
                self.fallback_model,
                timeout=_FALLBACK_TIMEOUT_SECONDS,
            )

            # Use fallback result if it has higher confidence
            if fallback_result and fallback_result.confidence > result.confidence:
                logger.info(
                    f"Fallback model improved confidence: {result.confidence:.2f} -> {fallback_result.confidence:.2f}"
                )
                return fallback_result

        return result

    def _generate_cache_key(
        self, claim_hash: str, source_id: str, excerpt_hash: str
    ) -> str:
        """Generate cache key for stance classification"""
        return (
            f"stance:{claim_hash}:{source_id}:{excerpt_hash}:{self.classifier_version}"
        )

    def _has_honest_cached_provenance(self, cached_result: Dict) -> bool:
        """Reject cache entries that predate exact model and pipeline provenance."""
        return cached_result.get(
            "classifier_version"
        ) == self.classifier_version and cached_result.get("model_version") in {
            self.primary_model,
            self.fallback_model,
        }

    def validate_batch_size(self, source_count: int) -> None:
        """Validate a batch size before any source loading or classification work."""
        if source_count > self.max_batch_sources:
            raise BatchClassificationLimitError(
                f"Maximum {self.max_batch_sources} sources allowed per batch classification request"
            )

    async def classify_stance(
        self,
        claim: str,
        claim_hash: str,
        source_id: UUID,
        source_excerpt: str,
        source_content_hash: str = "",
    ) -> Optional[Dict]:
        """
        Classify a single source's stance on a claim

        Args:
            claim: The claim text
            claim_hash: SHA256 hash of normalized claim
            source_id: UUID of the source
            source_excerpt: Relevant text excerpt from source
            source_content_hash: Content hash for the current source revision

        Returns:
            Classification result dict or None if failed
        """

        # Generate excerpt hash for caching
        excerpt_hash = hashlib.sha256(source_excerpt.encode("utf-8")).hexdigest()[:16]
        cache_key = self._generate_cache_key(claim_hash, str(source_id), excerpt_hash)

        # Check cache first
        if self.cache_service:
            cached_result = await self.cache_service.get_stance_classification(
                cache_key
            )
            if cached_result:
                if self._has_honest_cached_provenance(
                    cached_result
                ) and _has_grounded_justification(
                    source_excerpt,
                    cached_result.get("justification_excerpt"),
                    cached_result.get("stance"),
                ):
                    cached_result = dict(cached_result)
                    cached_result["source_content_hash"] = source_content_hash
                    logger.debug(f"Using cached classification for source {source_id}")
                    return cached_result

                logger.warning(
                    "Rejecting ungrounded cached stance classification for source %s",
                    source_id,
                )

        # Classify with LLM
        try:
            result = await self._classify_with_fallback(claim, source_excerpt)

            if not result:
                logger.error(f"Failed to classify stance for source {source_id}")
                return None

            if not _has_grounded_justification(
                source_excerpt, result.justification_excerpt, result.stance
            ):
                logger.warning(
                    "Rejecting ungrounded stance classification for source %s",
                    source_id,
                )
                return None

            # Convert to dict for storage/caching
            result_dict = {
                "source_id": str(source_id),
                "stance": result.stance,
                "confidence": result.confidence,
                "justification_excerpt": result.justification_excerpt,
                "model_version": result.model_version,
                "classifier_version": self.classifier_version,
                "source_content_hash": source_content_hash,
            }

            # Cache result
            if self.cache_service:
                await self.cache_service.set_stance_classification(
                    cache_key, result_dict, ttl=86400  # 24 hours
                )

            logger.info(
                f"Classified source {source_id}: {result.stance} (confidence: {result.confidence:.2f})"
            )
            return result_dict

        except Exception as e:
            logger.error(f"Unexpected error classifying source {source_id}: {e}")
            return None

    async def classify_sources_batch(
        self, claim: str, claim_hash: str, sources: List[Dict]
    ) -> List[Optional[Dict]]:
        """
        Classify multiple sources in parallel

        Args:
            claim: The claim text
            claim_hash: SHA256 hash of normalized claim
            sources: List of dicts with 'source_id' and 'excerpt' keys

        Returns:
            List of classification results (None for failed classifications)
        """

        self.validate_batch_size(len(sources))

        # Bound fan-out: an unbounded 100-source batch is the usual way to hit
        # provider 429s, and every 429 becomes a failed source.
        semaphore = asyncio.Semaphore(self.max_concurrent_classifications)

        async def _bounded(source: Dict) -> Optional[Dict]:
            async with semaphore:
                return await self.classify_stance(
                    claim=claim,
                    claim_hash=claim_hash,
                    source_id=source["source_id"],
                    source_excerpt=source["excerpt"],
                    source_content_hash=source["content_hash"],
                )

        tasks = [_bounded(source) for source in sources]

        # Each wave can spend the primary and fallback call deadlines. Keep
        # the batch deadline compatible with the four-source concurrency cap.
        waves = (len(sources) + self.max_concurrent_classifications - 1) // max(
            1, self.max_concurrent_classifications
        )
        batch_timeout = self.batch_timeout_seconds
        if batch_timeout is None:
            batch_timeout = max(
                _MIN_BATCH_TIMEOUT_SECONDS,
                waves * (_PRIMARY_TIMEOUT_SECONDS + _FALLBACK_TIMEOUT_SECONDS) + 5.0,
            )

        # Run classifications in parallel
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=batch_timeout,
            )
        except asyncio.TimeoutError as e:
            logger.error(
                f"Batch classification timed out after {batch_timeout}s "
                f"for {len(sources)} sources"
            )
            raise BatchClassificationTimeoutError(
                f"Batch classification timed out after {batch_timeout} seconds"
            ) from e

        # Handle exceptions
        processed_results = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(
                    f"Classification failed for source {sources[i]['source_id']}: {result}"
                )
                processed_results.append(None)
            else:
                processed_results.append(result)

        success_count = sum(1 for r in processed_results if r is not None)
        logger.info(
            f"Batch classification completed: {success_count}/{len(sources)} successful"
        )

        return processed_results
