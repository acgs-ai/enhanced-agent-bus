"""Critical-path tests: batch deduplication must never change a verdict.

Deduplication is an optimisation inside one batch. It must not carry state from
one batch to the next, and it must not produce a result that no validator
returned. Constitutional Hash: 608508a9bd224290

The tests stop at BatchMessageProcessor, the object the batch route calls.
"""

from __future__ import annotations

from typing import Any

import pytest

from enhanced_agent_bus.batch_processor import BatchMessageProcessor
from enhanced_agent_bus.batch_processor_infra.orchestrator import BatchProcessorOrchestrator
from enhanced_agent_bus.batch_processor_infra.queue import BatchRequestQueue
from enhanced_agent_bus.models import BatchRequest, BatchRequestItem
from enhanced_agent_bus.validators import ValidationResult

TENANT = "tenant-a"
FORBIDDEN = {"action": "forbidden"}
ALLOWED = {"action": "ok"}


def _item(content: dict[str, Any], **overrides: Any) -> BatchRequestItem:
    fields: dict[str, Any] = {"content": content, "from_agent": "agent-a", "tenant_id": TENANT}
    fields.update(overrides)
    return BatchRequestItem(**fields)


def _batch(*items: BatchRequestItem) -> BatchRequest:
    return BatchRequest(items=list(items), tenant_id=TENANT)


class _RecordingValidator:
    """Rejects FORBIDDEN content and records every item it is asked about."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, item: BatchRequestItem) -> ValidationResult:
        self.seen.append(item.content)
        ok = item.content != FORBIDDEN
        return ValidationResult(is_valid=ok, errors=[] if ok else ["denied"])


class _RecordingMessageProcessor:
    """Stands in for MessageProcessor behind BatchMessageProcessor."""

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def process(self, message: Any) -> ValidationResult:
        self.seen.append(message.content)
        ok = message.content != FORBIDDEN
        return ValidationResult(is_valid=ok, errors=[] if ok else ["denied"])


# --------------------------------------------------------------------------- queue


def test_queue_keeps_no_dedup_state_between_batches() -> None:
    queue = BatchRequestQueue()
    queue.deduplicate_requests(_batch(_item(FORBIDDEN)))

    unique, mapping = queue.deduplicate_requests(_batch(_item(ALLOWED), _item(FORBIDDEN)))

    assert [i.content for i in unique] == [ALLOWED, FORBIDDEN]
    assert mapping == {0: 0, 1: 1}


def test_queue_merges_identical_items_inside_one_batch() -> None:
    queue = BatchRequestQueue()

    unique, mapping = queue.deduplicate_requests(
        _batch(_item(ALLOWED), _item(FORBIDDEN), _item(ALLOWED))
    )

    assert [i.content for i in unique] == [ALLOWED, FORBIDDEN]
    assert mapping == {0: 0, 1: 1, 2: 0}


def test_queue_treats_reordered_content_keys_as_the_same_item() -> None:
    queue = BatchRequestQueue()

    unique, _ = queue.deduplicate_requests(_batch(_item({"a": 1, "b": 2}), _item({"b": 2, "a": 1})))

    assert len(unique) == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (float("-inf"), float("inf")),
        (None, float("nan")),
        (float("inf"), None),
        (1, 1.0),
        (1, True),
        ("abc", b"abc"),
        ([1, 2], {1, 2}),
        ({1: "a"}, {"1": "a"}),
        ([{True: "a"}], [{"true": "a"}]),
    ],
)
def test_queue_does_not_merge_values_that_only_look_alike_once_serialised(
    first: Any, second: Any
) -> None:
    queue = BatchRequestQueue()

    unique, mapping = queue.deduplicate_requests(
        _batch(_item({"amount": first}), _item({"amount": second}))
    )

    assert len(unique) == 2
    assert mapping == {0: 0, 1: 1}


def _nested(depth: int) -> dict[str, Any]:
    content: dict[str, Any] = {"leaf": True}
    for _ in range(depth):
        content = {"k": content}
    return content


async def test_content_too_deep_to_hash_is_still_validated_not_dropped() -> None:
    orchestrator = BatchProcessorOrchestrator()
    validator = _RecordingValidator()
    deep = _nested(600)

    response = await orchestrator.process_batch(_batch(_item(deep), _item(FORBIDDEN)), validator)

    assert len(validator.seen) == 2
    assert [i.valid for i in response.items] == [True, False]


async def test_out_of_range_value_does_not_inherit_an_in_range_verdict() -> None:
    orchestrator = BatchProcessorOrchestrator()
    seen: list[Any] = []

    async def at_most_100(item: BatchRequestItem) -> ValidationResult:
        seen.append(item.content["amount"])
        ok = item.content["amount"] <= 100
        return ValidationResult(is_valid=ok, errors=[] if ok else ["over limit"])

    response = await orchestrator.process_batch(
        _batch(_item({"amount": float("-inf")}), _item({"amount": float("inf")})), at_most_100
    )

    assert seen == [float("-inf"), float("inf")]
    assert [i.valid for i in response.items] == [True, False]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"to_agent": "agent-b"}, {"to_agent": "agent-c"}),
        ({"metadata": {"validated_by_agent": "v1"}}, {"metadata": {}}),
        ({"message_type": "governance_request"}, {"message_type": "task_request"}),
        ({"priority": 1}, {"priority": 3}),
        # ":" inside a field must not make two different items look alike.
        (
            {"tenant_id": "a", "from_agent": "b:c"},
            {"tenant_id": "a:b", "from_agent": "c"},
        ),
    ],
)
def test_queue_does_not_merge_items_that_differ_in_a_governed_field(
    first: dict[str, Any], second: dict[str, Any]
) -> None:
    queue = BatchRequestQueue()
    batch = BatchRequest(items=[_item(ALLOWED, **first), _item(ALLOWED, **second)])

    unique, mapping = queue.deduplicate_requests(batch)

    assert len(unique) == 2
    assert mapping == {0: 0, 1: 1}


# --------------------------------------------------------------------- orchestrator


async def test_resubmitted_rejected_item_is_validated_again_and_stays_rejected() -> None:
    orchestrator = BatchProcessorOrchestrator()
    validator = _RecordingValidator()

    first = await orchestrator.process_batch(_batch(_item(FORBIDDEN)), validator)
    second = await orchestrator.process_batch(_batch(_item(FORBIDDEN)), validator)

    assert [i.valid for i in first.items] == [False]
    assert [i.valid for i in second.items] == [False]
    assert second.items[0].validation_result != {"deduplicated": True, "cached": True}
    assert validator.seen == [FORBIDDEN, FORBIDDEN]


async def test_item_seen_in_an_earlier_batch_does_not_inherit_another_items_verdict() -> None:
    orchestrator = BatchProcessorOrchestrator()
    validator = _RecordingValidator()
    await orchestrator.process_batch(_batch(_item(FORBIDDEN)), validator)

    response = await orchestrator.process_batch(_batch(_item(ALLOWED), _item(FORBIDDEN)), validator)

    assert [i.valid for i in response.items] == [True, False]
    assert validator.seen == [FORBIDDEN, ALLOWED, FORBIDDEN]


async def test_earlier_larger_batch_cannot_break_a_later_smaller_one() -> None:
    orchestrator = BatchProcessorOrchestrator()
    validator = _RecordingValidator()
    await orchestrator.process_batch(
        _batch(_item({"n": 1}), _item({"n": 2}), _item(FORBIDDEN)), validator
    )

    response = await orchestrator.process_batch(
        _batch(_item({"n": 3}), _item(FORBIDDEN)), validator
    )

    assert [i.valid for i in response.items] == [True, False]


async def test_duplicates_inside_one_batch_are_validated_once_and_keep_their_own_ids() -> None:
    orchestrator = BatchProcessorOrchestrator()
    validator = _RecordingValidator()
    first, second = _item(FORBIDDEN), _item(FORBIDDEN)

    response = await orchestrator.process_batch(_batch(first, second), validator)

    assert validator.seen == [FORBIDDEN]
    assert [i.valid for i in response.items] == [False, False]
    assert [i.request_id for i in response.items] == [first.request_id, second.request_id]


# ------------------------------------------------------------------ batch processor


async def test_batch_processor_revalidates_a_resubmitted_rejected_item() -> None:
    message_processor = _RecordingMessageProcessor()
    processor = BatchMessageProcessor(message_processor=message_processor)

    first = await processor.process_batch(_batch(_item(FORBIDDEN)))
    second = await processor.process_batch(_batch(_item(FORBIDDEN)))

    assert [i.valid for i in first.items] == [False]
    assert [i.valid for i in second.items] == [False]
    assert message_processor.seen == [FORBIDDEN, FORBIDDEN]
