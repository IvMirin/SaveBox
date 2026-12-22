import asyncio

from savebox.priority import PrioritySlots


def test_pro_jumps_the_queue():
    async def run():
        slots, order = PrioritySlots(1), []

        async def job(name, prio):
            async with slots.hold(prio):
                order.append(name)
                await asyncio.sleep(0.01)

        holder = asyncio.create_task(job("first", 1))
        await asyncio.sleep(0)
        tasks = [asyncio.create_task(job("free1", 1)), asyncio.create_task(job("free2", 1)),
                 asyncio.create_task(job("pro", 0))]
        await asyncio.gather(holder, *tasks)
        return order

    assert asyncio.run(run()) == ["first", "pro", "free1", "free2"]


def test_cancelled_waiter_does_not_leak_slot():
    async def run():
        slots = PrioritySlots(1)
        await slots.acquire(1)
        waiter = asyncio.create_task(slots.acquire(1))
        await asyncio.sleep(0)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        slots.release()
        await asyncio.wait_for(slots.acquire(1), 1)  # must not hang
        return slots.is_busy

    assert asyncio.run(run()) is True
