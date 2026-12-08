"""Exercise the rendering pool without network, real images or real databases."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import os
import tempfile
import threading
import time
import unittest

_tmp = tempfile.TemporaryDirectory(prefix='cb-card-capacity-')
atexit.register(_tmp.cleanup)
os.environ['DB_FILE'] = os.path.join(_tmp.name, 'synthetic.sqlite')

bot = importlib.import_module('bot')


class CardRenderCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def test_render_workers_are_bounded_and_event_loop_stays_responsive(self):
        lock = threading.Lock()
        active = 0
        peak = 0
        def render(value):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with lock:
                active -= 1
            return value
        tasks = [asyncio.create_task(bot._render_card_in_worker(render, i)) for i in range(8)]
        await asyncio.sleep(0.005)
        self.assertFalse(all(task.done() for task in tasks))
        self.assertEqual(await asyncio.gather(*tasks), list(range(8)))
        self.assertLessEqual(peak, 2)
        self.assertGreater(peak, 0)

    async def test_render_errors_propagate(self):
        def render():
            raise ValueError('synthetic')
        with self.assertRaises(ValueError):
            await bot._render_card_in_worker(render)

    async def test_cancellation_does_not_create_additional_render_threads(self):
        lock = threading.Lock()
        started = threading.Event()
        release = threading.Event()
        active = 0
        peak = 0
        def render():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    started.set()
            release.wait(timeout=2)
            with lock:
                active -= 1
        first = [asyncio.create_task(bot._render_card_in_worker(render)) for _ in range(2)]
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        for task in first:
            task.cancel()
        await asyncio.gather(*first, return_exceptions=True)
        waiting = [asyncio.create_task(bot._render_card_in_worker(render)) for _ in range(2)]
        try:
            await asyncio.sleep(0.03)
            self.assertEqual(peak, 2)
            self.assertFalse(any(task.done() for task in waiting))
        finally:
            release.set()
            await asyncio.gather(*waiting)
        self.assertEqual(peak, 2)
