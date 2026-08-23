import asyncio
import ast
import datetime
from pathlib import Path
import unittest

from steam_api import (
    BackgroundTaskRegistry,
    SteamApiClient,
    chunked,
    cleanup_legacy_poll_tasks,
    parse_retry_after,
)


class FakeResponse:
    def __init__(self, status_code, payload=None, headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeHttpClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    async def get(self, url, params=None):
        self.calls.append((url, params))
        return self.responses.pop(0)

    async def aclose(self):
        self.closed = True


class FlakyHttpClient(FakeHttpClient):
    async def get(self, url, params=None):
        self.calls.append((url, params))
        if len(self.calls) == 1:
            raise RuntimeError("temporary network failure")
        return self.responses.pop(0)


class SteamApiClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_ids_do_not_send_request(self):
        http = FakeHttpClient([])
        api = SteamApiClient(["KEY"], client=http)

        result = await api.fetch_player_summaries([], retry_times=1)

        self.assertEqual(result, {})
        self.assertEqual(http.calls, [])

    async def test_missing_api_key_does_not_send_request(self):
        http = FakeHttpClient([])
        api = SteamApiClient([], client=http)

        result = await api.fetch_player_summaries(["1"], retry_times=1)

        self.assertEqual(result, {})
        self.assertEqual(http.calls, [])

    async def test_batch_query_deduplicates_and_maps_players(self):
        http = FakeHttpClient([
            FakeResponse(200, {"response": {"players": [
                {"steamid": "1", "personaname": "Alice", "personastate": 1},
                {"steamid": "2", "personaname": "Bob", "gameid": "10"},
            ]}})
        ])
        api = SteamApiClient(["KEY"], client=http, sleep=lambda _: asyncio.sleep(0))

        result = await api.fetch_player_summaries(["1", "1", "2"], retry_times=1)

        self.assertEqual(set(result), {"1", "2"})
        self.assertEqual(result["1"]["name"], "Alice")
        self.assertEqual(result["2"]["gameid"], "10")
        self.assertEqual(http.calls[0][1]["steamids"], "1,2")

    async def test_batch_query_splits_at_100_ids(self):
        ids = [str(i) for i in range(205)]
        responses = [FakeResponse(200, {"response": {"players": []}}) for _ in range(3)]
        http = FakeHttpClient(responses)
        api = SteamApiClient(["KEY"], client=http, sleep=lambda _: asyncio.sleep(0))

        await api.fetch_player_summaries(ids, retry_times=1)

        self.assertEqual([len(call[1]["steamids"].split(",")) for call in http.calls], [100, 100, 5])

    async def test_rate_limit_uses_retry_after_without_key_rotation(self):
        delays = []

        async def record_delay(delay):
            delays.append(delay)

        http = FakeHttpClient([
            FakeResponse(429, headers={"Retry-After": "7"}),
            FakeResponse(200, {"response": {"players": []}}),
        ])
        api = SteamApiClient(["KEY_A", "KEY_B"], client=http, sleep=record_delay)

        await api.fetch_player_summaries(["1"], retry_times=2)

        self.assertEqual(delays, [7.0])
        self.assertEqual(api.current_key_index, 0)
        self.assertEqual(http.calls[0][1]["key"], "KEY_A")
        self.assertEqual(http.calls[1][1]["key"], "KEY_A")

    async def test_forbidden_response_rotates_api_key(self):
        delays = []

        async def record_delay(delay):
            delays.append(delay)

        http = FakeHttpClient([
            FakeResponse(403),
            FakeResponse(200, {"response": {"players": []}}),
        ])
        api = SteamApiClient(["KEY_A", "KEY_B"], client=http, sleep=record_delay)

        await api.fetch_player_summaries(["1"], retry_times=2)

        self.assertEqual(api.current_key_index, 1)
        self.assertEqual(http.calls[1][1]["key"], "KEY_B")

    async def test_transient_network_error_is_retried(self):
        delays = []

        async def record_delay(delay):
            delays.append(delay)

        http = FlakyHttpClient([FakeResponse(200, {"response": {"players": []}})])
        api = SteamApiClient(["KEY"], client=http, sleep=record_delay, jitter=lambda *_: 1)

        result = await api.fetch_player_summaries(["1"], retry_times=2)

        self.assertEqual(result, {})
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(delays, [1.0])

    async def test_close_closes_shared_client(self):
        http = FakeHttpClient([])
        api = SteamApiClient(["KEY"], client=http)

        await api.close()

        self.assertTrue(http.closed)


class SteamApiHelpersTests(unittest.TestCase):
    def test_chunked(self):
        self.assertEqual(list(chunked(range(5), 2)), [[0, 1], [2, 3], [4]])

    def test_parse_retry_after(self):
        self.assertEqual(parse_retry_after("12"), 12.0)
        self.assertIsNone(parse_retry_after("not-a-delay"))

        now = datetime.datetime(2024, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
        future = now + datetime.timedelta(seconds=30)
        past = now - datetime.timedelta(seconds=10)
        future_header = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
        past_header = past.strftime("%a, %d %b %Y %H:%M:%S GMT")

        self.assertEqual(parse_retry_after(future_header, now=now), 30.0)
        self.assertEqual(parse_retry_after(past_header, now=now), 0.0)


class BackgroundTaskRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_all_waits_for_tasks_and_clears_registry(self):
        registry = BackgroundTaskRegistry()
        started = asyncio.Event()

        async def worker():
            started.set()
            await asyncio.sleep(60)

        task = registry.add(asyncio.create_task(worker()))
        await started.wait()
        await registry.cancel_all()

        self.assertEqual(registry.tasks, [])
        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())

        await registry.cancel_all()
        self.assertEqual(registry.tasks, [])

    async def test_completed_tasks_are_removed_from_registry(self):
        registry = BackgroundTaskRegistry()
        task = registry.add(asyncio.create_task(asyncio.sleep(0)))

        await task
        await asyncio.sleep(0)

        self.assertEqual(registry.tasks, [])


class LegacyPollTaskCleanupTests(unittest.IsolatedAsyncioTestCase):
    MAIN_PATH = str(Path(__file__).resolve().parents[1] / "main.py")

    @staticmethod
    def _compile_coroutine(name, filename):
        namespace = {"asyncio": asyncio}
        source = (
            f"async def {name}(self):\n"
            "    self.started.append('started')\n"
            "    await asyncio.Event().wait()\n"
        )
        exec(compile(source, filename, "exec"), namespace)
        return namespace[name]

    async def _cancel_remaining(self, tasks):
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancels_only_old_matching_poll_tasks(self):
        owner_type = type("SteamStatusMonitorV2", (), {})
        old_owner = owner_type()
        current_owner = owner_type()
        old_owner.started = []
        current_owner.started = []

        global_loop = self._compile_coroutine("global_poll_and_log_loop", self.MAIN_PATH)
        init_loop = self._compile_coroutine("init_poll_time_once", self.MAIN_PATH)
        unrelated = self._compile_coroutine("unrelated_worker", self.MAIN_PATH)
        other_file_loop = self._compile_coroutine(
            "global_poll_and_log_loop", str(Path(self.MAIN_PATH).with_name("other.py"))
        )

        old_tasks = [
            asyncio.create_task(global_loop(old_owner)),
            asyncio.create_task(init_loop(old_owner)),
        ]
        survivors = [
            asyncio.create_task(global_loop(current_owner)),
            asyncio.create_task(unrelated(old_owner)),
            asyncio.create_task(other_file_loop(old_owner)),
        ]
        await asyncio.sleep(0)

        removed = await cleanup_legacy_poll_tasks(current_owner, self.MAIN_PATH)

        self.assertEqual(removed, 2)
        self.assertTrue(all(task.done() and task.cancelled() for task in old_tasks))
        self.assertTrue(all(not task.done() for task in survivors))
        self.assertEqual(
            await cleanup_legacy_poll_tasks(current_owner, self.MAIN_PATH),
            0,
        )
        await self._cancel_remaining(survivors)

    async def test_no_matching_tasks_returns_zero(self):
        owner_type = type("SteamStatusMonitorV2", (), {})
        current_owner = owner_type()

        self.assertEqual(
            await cleanup_legacy_poll_tasks(current_owner, self.MAIN_PATH),
            0,
        )

    async def test_start_background_tasks_waits_for_cleanup(self):
        main_path = Path(self.MAIN_PATH)
        tree = ast.parse(main_path.read_text(encoding="utf-8"), filename=str(main_path))
        method = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_start_background_tasks"
        )
        module = ast.Module(body=[method], type_ignores=[])
        ast.fix_missing_locations(module)

        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def fake_cleanup(owner, filename):
            cleanup_started.set()
            await release_cleanup.wait()
            return 1

        class FakeLogger:
            def info(self, message):
                pass

        namespace = {
            "asyncio": asyncio,
            "cleanup_legacy_poll_tasks": fake_cleanup,
            "logger": FakeLogger(),
            "__file__": str(main_path),
        }
        exec(compile(module, str(main_path), "exec"), namespace)

        class Owner:
            def __init__(self):
                self._background_tasks = BackgroundTaskRegistry()
                self.started = []

            async def global_poll_and_log_loop(self):
                self.started.append("global")
                await asyncio.Event().wait()

            async def init_poll_time_once(self):
                self.started.append("init")
                await asyncio.Event().wait()

        owner = Owner()
        start_task = asyncio.create_task(namespace["_start_background_tasks"](owner))
        await cleanup_started.wait()
        await asyncio.sleep(0)
        self.assertEqual(owner.started, [])
        self.assertEqual(owner._background_tasks.tasks, [])

        release_cleanup.set()
        await start_task
        await asyncio.sleep(0)
        self.assertCountEqual(owner.started, ["global", "init"])
        self.assertEqual(len(owner._background_tasks.tasks), 2)
        await owner._background_tasks.cancel_all()


if __name__ == "__main__":
    unittest.main()
