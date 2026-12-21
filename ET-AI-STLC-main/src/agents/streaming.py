"""Supervisor event streaming with invocation cleanup and responsive event loops."""
import asyncio
from contextlib import aclosing
from typing import Any, AsyncIterator, Sequence

from andromeda import BaseMessage
from andromeda.core import Supervisor
from andromeda.utils.langtils import structured_events_from_stream


def run_with_responsive_loop(coroutine):
    """Keep worker completion and executor shutdown responsive on constrained hosts."""
    def loop_factory():
        loop = asyncio.new_event_loop()
        def keep_responsive():
            loop.call_later(0.05, keep_responsive)
        loop.call_soon(keep_responsive)
        return loop

    # The timer must survive Runner.close(), which also waits for worker-thread
    # callbacks while shutting down the default executor. Loop.close clears it.
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(coroutine)


async def supervisor_events(
    supervisor: Supervisor, messages: Sequence[BaseMessage]
) -> AsyncIterator[dict[str, Any]]:
    """Keep native invocation cleanup and Andromeda's event normalization.

    Use the native stream and shared normalizer for compatibility with both the
    1.2.2 wrapper lock defect and the fixed 1.2.5 wrapper.
    """
    async with aclosing(
        supervisor.astream(list(messages), stream_mode="events")
    ) as events:
        async for event in structured_events_from_stream(
            events, output_standard=supervisor.output_standard
        ):
            yield event
