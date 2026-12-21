from __future__ import annotations

import asyncio
import gc
import warnings

import pytest

from hypercorn.asyncio.task_group import TaskGroup
from hypercorn.asyncio.worker_context import AsyncioSingleTask


@pytest.mark.asyncio
async def test_restart_after_task_group_finished() -> None:
    single_task = AsyncioSingleTask()
    task_group = TaskGroup(asyncio.get_running_loop())

    async def action() -> None:
        await asyncio.sleep(0)

    async with task_group:
        pass

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await single_task.restart(task_group, action)
        gc.collect()

    assert single_task._handle is None
    assert not [
        warning
        for warning in caught
        if issubclass(warning.category, RuntimeWarning)
        and "was never awaited" in str(warning.message)
    ]
