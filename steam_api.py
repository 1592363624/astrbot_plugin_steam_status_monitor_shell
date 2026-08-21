"""Small, testable helpers for Steam Web API polling."""

import asyncio
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

PLAYER_SUMMARIES_URL = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v2/"
RATE_LIMIT_STATUSES = {420, 429}


def chunked(items, size):
    """Yield list-sized chunks while preserving input order."""
    if size <= 0:
        raise ValueError("size must be positive")
    values = list(items)
    return [values[index:index + size] for index in range(0, len(values), size)]


def parse_retry_after(value, now=None):
    """Parse Retry-After seconds or an HTTP date into a non-negative delay."""
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        return max(0.0, (retry_at - current).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


class BackgroundTaskRegistry:
    """Tracks plugin-owned tasks so they can be cancelled during unload."""

    def __init__(self):
        self.tasks = []

    def add(self, task):
        self.tasks.append(task)
        task.add_done_callback(self._discard)
        return task

    def _discard(self, task):
        try:
            self.tasks.remove(task)
        except ValueError:
            pass

    async def cancel_all(self):
        tasks = list(self.tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()


class SteamApiClient:
    """Shared async client for batched Steam player-summary requests."""

    def __init__(self, api_keys, client=None, timeout=15, sleep=None, jitter=None):
        self.api_keys = [key for key in (api_keys or []) if key]
        self.current_key_index = 0
        self.client = client
        self.timeout = timeout
        self.sleep = sleep or asyncio.sleep
        self.jitter = jitter or random.uniform

    @property
    def current_key(self):
        if not self.api_keys:
            return ""
        return self.api_keys[self.current_key_index]

    async def _ensure_client(self):
        if self.client is None:
            import httpx

            self.client = httpx.AsyncClient(timeout=self.timeout)

    async def close(self):
        if self.client is not None and hasattr(self.client, "aclose"):
            await self.client.aclose()
        self.client = None

    def _rotate_key(self):
        if len(self.api_keys) < 2:
            return False
        self.current_key_index = (self.current_key_index + 1) % len(self.api_keys)
        return True

    async def fetch_player_summaries(self, steam_ids, retry_times=3):
        """Return `{steamid: normalized_status}` for up to 100 IDs per request."""
        ids = []
        seen = set()
        for steam_id in steam_ids or []:
            steam_id = str(steam_id).strip()
            if steam_id and steam_id not in seen:
                seen.add(steam_id)
                ids.append(steam_id)
        if not ids or not self.current_key:
            return {}

        await self._ensure_client()
        results = {}
        for batch in chunked(ids, 100):
            results.update(await self._fetch_batch(batch, max(1, int(retry_times))))
        return results

    async def _fetch_batch(self, steam_ids, retry_times):
        backoff = 1.0
        for attempt in range(retry_times):
            try:
                response = await self.client.get(
                    PLAYER_SUMMARIES_URL,
                    params={"key": self.current_key, "steamids": ",".join(steam_ids)},
                )
            except Exception:
                if attempt < retry_times - 1:
                    await self.sleep(backoff * self.jitter(0.5, 1.5))
                    backoff *= 2
                continue
            status_code = response.status_code
            if status_code == 200:
                try:
                    return self._normalize_players(response.json())
                except Exception:
                    if attempt < retry_times - 1:
                        await self.sleep(backoff * self.jitter(0.5, 1.5))
                        backoff *= 2
                    continue

            if status_code == 403:
                rotated = self._rotate_key()
                if rotated and attempt < retry_times - 1:
                    await self.sleep(backoff)
                    backoff *= 2
                    continue

            if status_code in RATE_LIMIT_STATUSES:
                retry_after = parse_retry_after(getattr(response, "headers", {}).get("Retry-After"))
                delay = retry_after if retry_after is not None else backoff * self.jitter(0.5, 1.5)
            else:
                delay = backoff * self.jitter(0.5, 1.5)

            if attempt < retry_times - 1:
                await self.sleep(delay)
                backoff *= 2

        return {}

    @staticmethod
    def _normalize_players(payload):
        players = (payload or {}).get("response", {}).get("players", [])
        normalized = {}
        for player in players:
            steam_id = player.get("steamid")
            if not steam_id:
                continue
            normalized[str(steam_id)] = {
                "name": player.get("personaname"),
                "gameid": player.get("gameid"),
                "lastlogoff": player.get("lastlogoff"),
                "gameextrainfo": player.get("gameextrainfo"),
                "personastate": player.get("personastate", 0),
                "avatarfull": player.get("avatarfull"),
                "avatar": player.get("avatar"),
            }
        return normalized
