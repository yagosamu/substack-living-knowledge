"""Registration of add-publication (#9) and its production entry point."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

import inngest
import pytest

from living_kb.config import settings
from living_kb.inngest_app import functions, handle_add_publication


def _config(local_id: str) -> dict[str, Any]:
    (fn,) = [fn for fn in functions if fn.local_id == local_id]
    config: dict[str, Any] = fn.get_config("http://app/api/inngest").main.model_dump(
        exclude_none=True
    )
    return config


def test_add_publication_is_registered_on_publication_added_with_retries() -> None:
    config = _config("add-publication")

    assert config["triggers"] == [{"event": "kb/publication.added"}]
    (step,) = config["steps"].values()
    assert step["retries"] == {"attempts": settings.step_retries}


class FakeStep:
    async def run(self, step_id: str, handler: Callable[[], Awaitable[object]]) -> object:
        return await handler()


class FakeEvent:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.id = event_id
        self.data = data


class FakeContext:
    def __init__(self, event_id: str, data: dict[str, Any]) -> None:
        self.step = FakeStep()
        self.event = FakeEvent(event_id, data)
        self.run_id = "01KRUN"


@pytest.mark.parametrize("data", [{}, {"feed_url": "not a url"}], ids=["missing", "not-a-url"])
def test_the_registered_handler_rejects_a_malformed_event_as_non_retriable(
    data: dict[str, Any],
) -> None:
    # No network or database is touched: a malformed event fails before any port is used.
    ctx = cast(inngest.Context, FakeContext("01KEVENT", data))

    with pytest.raises(inngest.NonRetriableError):
        asyncio.run(handle_add_publication(ctx))
