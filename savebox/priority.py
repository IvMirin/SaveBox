"""Priority slot pool: PRO jobs are served before free ones (hypothesis: speed/priority is why users pay)."""
import asyncio
import heapq
import itertools
from contextlib import asynccontextmanager


class PrioritySlots:
    def __init__(self, size: int):
        self._free = size
        self._heap: list = []
        self._seq = itertools.count()

    @property
    def is_busy(self) -> bool:
        return self._free <= 0 or bool(self._heap)

    @property
    def waiting(self) -> int:
        return sum(1 for _, _, f in self._heap if not f.done())

    async def acquire(self, priority: int) -> None:
        """Lower priority number = served first; FIFO within one priority."""
        if self._free > 0 and not self._heap:
            self._free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (priority, next(self._seq), fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()  # slot was granted at the moment of cancellation
            raise

    def release(self) -> None:
        self._free += 1
        while self._free > 0 and self._heap:
            _, _, fut = heapq.heappop(self._heap)
            if not fut.done():
                self._free -= 1
                fut.set_result(None)

    @asynccontextmanager
    async def hold(self, priority: int):
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()
