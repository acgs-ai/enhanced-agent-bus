"""
Batch Request Queue for ACGS-2 Enhanced Agent Bus
Constitutional Hash: 608508a9bd224290

Manages batch request deduplication, priority sorting, and queue operations.
"""

import hashlib
import json

from enhanced_agent_bus.models import BatchRequest, BatchRequestItem
from enhanced_agent_bus.observability.structured_logging import get_logger

logger = get_logger(__name__)


def _refuse_ambiguous_value(value: object) -> str:
    """Stop ``json.dumps`` guessing a form for a value JSON has no type for."""
    raise TypeError(f"no unambiguous JSON form for {type(value).__name__}")


def _has_only_string_keys(value: object) -> bool:
    """``json.dumps`` writes the keys 1, True and None as "1", "true" and "null"."""
    if isinstance(value, dict):
        return all(isinstance(k, str) and _has_only_string_keys(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_has_only_string_keys(v) for v in value)
    return True


class BatchRequestQueue:
    """Collapses identical items inside one batch so each is validated once.

    Deduplication keeps no state between batches. An item's verdict depends on
    the sender's role and on policy at the time it is validated, so a verdict
    from an earlier batch must never stand in for a new validation.
    """

    def __init__(self, enable_deduplication: bool = True, max_cache_size: int = 10000):
        self.enable_deduplication = enable_deduplication
        # Kept for call compatibility. Nothing is cached between batches.
        self.max_cache_size = max_cache_size

    def deduplicate_requests(
        self, batch_request: BatchRequest
    ) -> tuple[list[BatchRequestItem], dict[int, int]]:
        # Check both queue-level and batch-level deduplication settings
        if not self.enable_deduplication or not getattr(batch_request, "deduplicate", True):
            # Return identity mapping when deduplication is disabled
            return list(batch_request.items), {i: i for i in range(len(batch_request.items))}

        unique_items: list[BatchRequestItem] = []
        index_mapping: dict[int, int] = {}
        # Local to this call: one processor serves many batches, some concurrently.
        first_seen: dict[str, int] = {}

        for idx, item in enumerate(batch_request.items):
            content_hash = self._compute_content_hash(item)
            first_index = first_seen.get(content_hash) if content_hash is not None else None

            if first_index is not None:
                index_mapping[idx] = first_index
                logger.debug(f"Duplicate item at index {idx}, mapped to {first_index}")
                continue

            if content_hash is not None:
                first_seen[content_hash] = len(unique_items)
            index_mapping[idx] = len(unique_items)
            unique_items.append(item)

        logger.info(
            f"Deduplicated {len(batch_request.items)} items to {len(unique_items)} unique items"
        )
        return unique_items, index_mapping

    def _compute_content_hash(self, item: BatchRequestItem) -> str | None:
        """Hash every field that can affect an item's verdict.

        Only ``request_id`` is left out: it identifies the item, and validators
        must not base a verdict on it. Returns ``None`` when the item cannot be
        written unambiguously, and the caller then treats it as unique.

        The dump stays in Python mode on purpose. Pydantic's JSON mode writes
        NaN, Infinity and -Infinity all as null, and turns bytes and sets into
        strings and lists, so different items would share one key.
        """
        try:
            fields = item.model_dump(exclude={"request_id"})
            if not _has_only_string_keys(fields):
                return None
            canonical = json.dumps(
                fields,
                sort_keys=True,
                separators=(",", ":"),
                default=_refuse_ambiguous_value,
            )
        except (TypeError, ValueError, AttributeError, RecursionError):
            # RecursionError: content nested too deep to walk. Still validated, as unique.
            return None
        # SHA-256, not a short non-cryptographic hash: a collision would hand one
        # item another item's verdict.
        return hashlib.sha256(canonical.encode()).hexdigest()

    def clear_cache(self) -> None:
        """Kept for call compatibility. There is no cache to clear."""

    def get_cache_size(self) -> int:
        """Kept for call compatibility. Always 0: nothing is cached between batches."""
        return 0
