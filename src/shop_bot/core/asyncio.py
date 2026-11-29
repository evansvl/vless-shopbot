import asyncio


async def run_sync(function, *args, **kwargs):
    """Do not release an operation lock while its cancelled DB thread is still committing."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        # Retrieve a thread exception, but preserve cancellation of the caller.
        if not task.cancelled():
            task.exception()
        raise
