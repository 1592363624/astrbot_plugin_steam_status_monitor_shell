import asyncio
import datetime
import unittest

from steam_api import BackgroundTaskRegistry, SteamApiClient, chunked, parse_retry_after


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


if __name__ == "__main__":
    unittest.main()
