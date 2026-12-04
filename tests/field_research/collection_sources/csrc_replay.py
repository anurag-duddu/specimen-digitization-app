"""Replay of the collection sources' recorded answers; no test touches the network.

Each recording under tests/fixtures/collection_sources/<source>/<name>.json is one live
exchange, made politely (at most one request a second per host) from the owner's
workstation on 2026-12-03: {"name", "method", "url", "form", "status", "headers",
"body", "recorded"}. A request matches a recording when its host, its decoded path and
its sorted query parameters are the same, so "%20" and "+" spellings of a space agree.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import httpx

from specimen_digitization.application.storage import LocalBlobs
from specimen_digitization.field_research.sources import (
    COLLECTION_SOURCES,
    SOURCES,
    ApprovedSources,
)

FIXTURES = Path(__file__).parents[2] / "fixtures" / "collection_sources"


def recorded(source: str, name: str) -> dict:
    return json.loads((FIXTURES / source / f"{name}.json").read_text(encoding="utf-8"))


def request_key(url: str) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    parts = urlsplit(url)
    return (
        parts.hostname or "",
        unquote(parts.path),
        tuple(sorted(parse_qsl(parts.query, keep_blank_values=True))),
    )


class Replay:
    """An adapter's `fetch`, answering from recordings and keeping every URL asked."""

    def __init__(self, *recordings: dict):
        self._answers = {request_key(item["url"]): item for item in recordings}
        self.urls: list[str] = []

    async def __call__(self, url: str, params) -> tuple[int, bytes]:
        target = url + ("?" + urlencode(dict(params)) if params else "")
        self.urls.append(target)
        item = self._answers.get(request_key(target))
        if item is None:
            raise AssertionError(f"no recording answers {target}")
        return item["status"], item["body"].encode("utf-8")


class Clock:
    """A fake monotonic clock whose sleep returns at once (test_sources.Clock)."""

    def __init__(self):
        self.slept: list[float] = []
        self._now = contextvars.ContextVar("csrc_now", default=0.0)

    def __call__(self) -> float:
        return self._now.get()

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self._now.set(self._now.get() + seconds)
        await asyncio.sleep(0)


class Server:
    """An offline provider for ApprovedSources: answers each request from the
    recordings (an unknown request fails the test) and keeps every request."""

    def __init__(self, *recordings: dict):
        self._answers = {request_key(item["url"]): item for item in recordings}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self._answers.get(request_key(str(request.url)))
        if item is None:
            raise AssertionError(f"no recording answers {request.url}")
        headers = {
            key: value
            for key, value in (item.get("headers") or {}).items()
            if key.lower() in ("content-type", "location")
        }
        return httpx.Response(item["status"], headers=headers, content=item["body"].encode("utf-8"))


def approved(tmp_path, *recordings: dict, sources=(*SOURCES, *COLLECTION_SOURCES)):
    """ApprovedSources for one record whose sources include the collection sources,
    over an offline Server, a fake clock and a local blob store."""
    clock = Clock()
    server = Server(*recordings)
    blobs = LocalBlobs(tmp_path / "blobs")
    tools = ApprovedSources(
        blobs=blobs,
        client=httpx.AsyncClient(transport=httpx.MockTransport(server)),
        sleep=clock.sleep,
        clock=clock,
        sources=sources,
    )
    return tools, server, blobs
