"""AI-Powered Thread Summarization Service.

Uses LLM to generate concise summaries for chat threads
based on the conversation content.
"""

import asyncio
import functools
import logging
from datetime import datetime, timedelta
from typing import Optional, Union
from uuid import UUID, uuid4

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.direct_openai import DIRECT_URL, LUNA, completion_text
from src.models.chat_message import ChatMessage, MessageRole
from src.models.thread import Thread

logger = logging.getLogger(__name__)

# Minimum messages required before generating summary
MIN_MESSAGES_FOR_SUMMARY = 3

# Rate limit: minimum time between summary updates (seconds)
SUMMARY_RATE_LIMIT_SECONDS = 300  # 5 minutes

# A generation that loses its worker must not block a thread forever. The
# cooldown is still the durable guard after a summary is persisted.
SUMMARY_INFLIGHT_LEASE_SECONDS = 60

# Maximum summary length
MAX_SUMMARY_LENGTH = 150


def rate_limit_key(thread_id: Union[str, UUID]) -> str:
    """Redis key gating summary regeneration.

    Single-sourced so the cheap pre-check in ``enqueue_summarization`` can
    never drift from the worker's rate limit — both must hash to this key.
    """
    return f"thread_summary:{thread_id}:last_generated"


def inflight_key(thread_id: Union[str, UUID]) -> str:
    """Redis key for the short-lived summary generation lease."""
    return f"thread_summary:{thread_id}:inflight"


_RELEASE_INFLIGHT_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""


@functools.lru_cache(maxsize=1)
def _sync_redis_client():
    """Cached sync Redis client for the cheap enqueue pre-check.

    Mirrors ``ThreadSummarizationService.redis_client`` construction; short
    socket timeouts so a Redis stall can't slow the request path.
    """
    import redis

    return redis.Redis.from_url(
        settings.REDIS_URL or "redis://localhost:6379/0",
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def enqueue_summarization(thread_id: Union[str, UUID]) -> None:
    """Enqueue the summarization task, skipping turns the worker would just
    rate-limit away.

    The worker's ``should_summarize`` discards ~every turn via a 5-minute
    Redis key, so a cheap sync ``EXISTS`` on that same key lets most turns
    skip the ``.delay()`` broker round-trip. Degrade-safe: any Redis error
    falls through to enqueue.
    """
    try:
        if _sync_redis_client().exists(rate_limit_key(str(thread_id))):
            return
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "Summarization enqueue pre-check failed for %s: %s", thread_id, exc
        )

    from src.tasks.summarize_thread_task import summarize_thread_task

    summarize_thread_task.delay(str(thread_id))


# Prompt for summary generation
SUMMARY_GENERATION_PROMPT = """Summarize this conversation in 1-2 sentences (max 150 characters).
Focus on: main topic, key decisions or findings, current status.

Conversation:
{messages}

Respond with ONLY the summary, nothing else."""


class ThreadSummarizationService:
    """Service for generating AI-powered thread summaries."""

    def __init__(self, db: Session):
        self.db = db
        self._redis_client = None

    @property
    def redis_client(self):
        """Lazy load Redis client."""
        if self._redis_client is None:
            try:
                import redis

                self._redis_client = redis.Redis.from_url(
                    settings.REDIS_URL or "redis://localhost:6379/0",
                    decode_responses=True,
                    # R2-L8: unbounded socket waits pinned a Celery slot for
                    # as long as Redis stayed dark.
                    socket_connect_timeout=2,
                    socket_timeout=2,
                )
            except Exception as e:
                logger.warning(f"Failed to connect to Redis: {e}")
        return self._redis_client

    def should_summarize(self, thread: Thread) -> bool:
        """
        Check if a thread should be summarized.

        Args:
            thread: Thread model instance

        Returns:
            True if summary should be generated
        """
        # Must have minimum messages
        if thread.message_count < MIN_MESSAGES_FOR_SUMMARY:
            return False

        # Check rate limit via Redis
        if self.redis_client:
            try:
                rate_key = rate_limit_key(thread.id)
                if self.redis_client.exists(rate_key):
                    logger.debug(f"Thread {thread.id} summary rate limited")
                    return False
            except Exception as e:
                logger.warning(f"Redis rate limit check failed: {e}")

        return True

    def _set_rate_limit(self, thread_id: UUID) -> None:
        """Set rate limit key in Redis."""
        if self.redis_client:
            try:
                rate_key = rate_limit_key(thread_id)
                self.redis_client.setex(
                    rate_key, SUMMARY_RATE_LIMIT_SECONDS, datetime.utcnow().isoformat()
                )
            except Exception as e:
                logger.warning(f"Failed to set rate limit: {e}")

    def _acquire_inflight(self, thread_id: UUID) -> Optional[str]:
        """Acquire a tokenized, bounded lease or fail open if Redis is down."""
        token = uuid4().hex
        client = self.redis_client
        if not client:
            return token
        try:
            acquired = client.set(
                inflight_key(thread_id),
                token,
                nx=True,
                ex=SUMMARY_INFLIGHT_LEASE_SECONDS,
            )
        except Exception as e:
            logger.warning(f"Failed to acquire summary in-flight lease: {e}")
            return token
        return token if acquired else None

    def _release_inflight(self, thread_id: UUID, token: Optional[str]) -> None:
        """Release only our own lease; an expired/reacquired lease survives."""
        if not token or not self.redis_client:
            return
        try:
            self.redis_client.eval(
                _RELEASE_INFLIGHT_SCRIPT,
                1,
                inflight_key(thread_id),
                token,
            )
        except Exception as e:
            logger.warning(f"Failed to release summary in-flight lease: {e}")

    def _persist_summary(
        self,
        thread: Thread,
        thread_id: UUID,
        summary: str,
        inflight_token: Optional[str],
    ) -> None:
        """Persist a summary, arm cooldown, and clear our completed lease."""
        self._update_thread_summary(thread, summary)
        self._set_rate_limit(thread_id)
        self._release_inflight(thread_id, inflight_token)

    def _format_messages_for_prompt(
        self,
        messages: list[ChatMessage],
        max_chars: int = 2000,
        *,
        recent_window: int = 40,
    ) -> str:
        """
        Format messages for the summary prompt.

        Args:
            messages: List of ChatMessage objects
            max_chars: Maximum characters to include

        Returns:
            Formatted message string
        """
        if len(messages) > recent_window:
            # R2-M11: recent turns carry the live context; the old loop walked
            # ascending and summarized only a thread's OPENING turns.
            messages = messages[-recent_window:]

        formatted = []
        total_chars = 0

        for msg in reversed(messages):
            role = "User" if msg.role == MessageRole.USER else "Assistant"
            content = msg.content or ""

            # Truncate individual messages if too long
            if len(content) > 500:
                content = content[:497] + "..."

            line = f"{role}: {content}"

            if total_chars + len(line) > max_chars:
                break

            formatted.append(line)
            total_chars += len(line) + 1  # +1 for newline

        return "\n".join(reversed(formatted))  # chronological order restored

    async def generate_summary(
        self, thread_id: UUID, force: bool = False, timeout: float = 10.0
    ) -> Optional[str]:
        """
        Generate a summary for a thread.

        Args:
            thread_id: Thread UUID
            force: Skip rate limit check
            timeout: Maximum time to wait for AI response

        Returns:
            Generated summary or None if generation fails
        """
        # Load thread with messages
        thread = self.db.query(Thread).filter(Thread.id == thread_id).first()

        if not thread:
            logger.warning(f"Thread {thread_id} not found")
            return None

        # Check if we should summarize
        if not force and not self.should_summarize(thread):
            logger.debug(f"Thread {thread_id} does not need summarization")
            return thread.summary

        inflight_token = self._acquire_inflight(thread_id)
        if inflight_token is None:
            logger.debug(f"Thread {thread_id} summary generation already in flight")
            return thread.summary

        # Get messages
        messages = (
            self.db.query(ChatMessage)
            .filter(ChatMessage.thread_id == thread_id)
            .filter(ChatMessage.is_deleted == False)
            .filter(ChatMessage.superseded_by_message_id.is_(None))
            .order_by(ChatMessage.created_at.asc())
            .all()
        )

        if not messages:
            logger.warning(f"No messages found for thread {thread_id}")
            self._release_inflight(thread_id, inflight_token)
            return None

        # Format messages for prompt
        messages_text = self._format_messages_for_prompt(messages)

        try:
            # Try to use OpenAI if available
            if settings.OPENAI_API_KEY:
                summary = await self._generate_with_openai(messages_text, timeout)
                if summary:
                    self._persist_summary(thread, thread_id, summary, inflight_token)
                    return summary

            # Fallback to Anthropic if available
            if settings.NOUS_LLM_PROVIDER != "openai" and settings.ANTHROPIC_API_KEY:
                summary = await self._generate_with_anthropic(messages_text, timeout)
                if summary:
                    self._persist_summary(thread, thread_id, summary, inflight_token)
                    return summary

            # No API keys configured, use fallback. Still set the rate limit:
            # without it every eligible turn regenerates + commits the summary
            # (the only-Azure-keys dev config always lands here).
            summary = self._generate_fallback_summary(messages)
            self._persist_summary(thread, thread_id, summary, inflight_token)
            return summary

        except asyncio.TimeoutError:
            logger.warning(f"Summary generation timed out for thread {thread_id}")
            fallback = self._generate_fallback_summary(messages)
            # R2-L7: persist — callers previously got a string never stored,
            # so every following turn regenerated and re-paid.
            self._persist_summary(thread, thread_id, fallback, inflight_token)
            return fallback
        except Exception as e:
            logger.error(f"Summary generation failed for thread {thread_id}: {e}")
            self._release_inflight(thread_id, inflight_token)
            return None

    def _update_thread_summary(self, thread: Thread, summary: str) -> None:
        """Update thread summary in database."""
        thread.summary = summary
        self.db.commit()
        logger.info(f"Updated summary for thread {thread.id}")

    async def _generate_with_openai(
        self, messages_text: str, timeout: float
    ) -> Optional[str]:
        """Generate summary using OpenAI API."""
        try:
            import openai

            async with openai.AsyncOpenAI(
                api_key=settings.OPENAI_API_KEY,
                **(
                    {"base_url": DIRECT_URL}
                    if settings.NOUS_LLM_PROVIDER == "openai"
                    else {}
                ),
            ) as client:  # R2-L14: close per-call client
                summary = await asyncio.wait_for(
                    completion_text(
                        client,
                        model=(
                            LUNA
                            if settings.NOUS_LLM_PROVIDER == "openai"
                            else "gpt-3.5-turbo"
                        ),
                        messages=[
                            {
                                "role": "system",
                                "content": "You are a helpful assistant that creates concise conversation summaries.",
                            },
                            {
                                "role": "user",
                                "content": SUMMARY_GENERATION_PROMPT.format(
                                    messages=messages_text
                                ),
                            },
                        ],
                        max_tokens=100,
                        temperature=0.3,
                    ),
                    timeout=timeout,
                )

                if not summary:
                    logger.warning("OpenAI returned empty response")
                    return None

                return self._clean_summary(summary.strip())

        except ImportError:
            logger.debug("OpenAI package not installed")
            return None

    async def _generate_with_anthropic(
        self, messages_text: str, timeout: float
    ) -> Optional[str]:
        """Generate summary using Anthropic API."""
        try:
            import anthropic

            async with anthropic.AsyncAnthropic(
                api_key=settings.ANTHROPIC_API_KEY
            ) as client:  # R2-L14: close per-call client
                response = await asyncio.wait_for(
                    client.messages.create(
                        model="claude-3-haiku-20240307",
                        max_tokens=100,
                        messages=[
                            {
                                "role": "user",
                                "content": SUMMARY_GENERATION_PROMPT.format(
                                    messages=messages_text
                                ),
                            }
                        ],
                    ),
                    timeout=timeout,
                )

                if not response.content or not response.content[0].text:
                    logger.warning("Anthropic returned empty response")
                    return None

                summary = response.content[0].text.strip()
                return self._clean_summary(summary)

        except ImportError:
            logger.debug("Anthropic package not installed")
            return None

    def _clean_summary(self, summary: str) -> str:
        """Clean and truncate summary."""
        # Remove quotes
        summary = summary.strip("\"'")

        # Ensure max length
        if len(summary) > MAX_SUMMARY_LENGTH:
            # Try to cut at sentence boundary
            truncated = summary[: MAX_SUMMARY_LENGTH - 3]
            last_period = truncated.rfind(".")
            if last_period > MAX_SUMMARY_LENGTH // 2:
                summary = truncated[: last_period + 1]
            else:
                # Cut at word boundary
                last_space = truncated.rfind(" ")
                if last_space > MAX_SUMMARY_LENGTH // 2:
                    summary = truncated[:last_space] + "..."
                else:
                    summary = truncated + "..."

        return summary

    def _generate_fallback_summary(self, messages: list[ChatMessage]) -> str:
        """
        Generate a basic summary without AI.

        Uses heuristics to create a simple summary.
        """
        if not messages:
            return "Empty conversation"

        # Get first user message as topic indicator
        first_user_msg = None
        for msg in messages:
            if msg.role == MessageRole.USER and msg.content:
                first_user_msg = msg.content
                break

        if not first_user_msg:
            return f"Conversation with {len(messages)} messages"

        # Truncate and clean
        topic = first_user_msg[:100].strip()
        if len(first_user_msg) > 100:
            last_space = topic.rfind(" ")
            if last_space > 50:
                topic = topic[:last_space]
            topic += "..."

        return f"Discussion about: {topic}"


def get_thread_summarization_service(db: Session) -> ThreadSummarizationService:
    """Factory function to create ThreadSummarizationService."""
    return ThreadSummarizationService(db)
