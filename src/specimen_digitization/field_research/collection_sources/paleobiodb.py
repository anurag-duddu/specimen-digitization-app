"""Placeholder: the paleobiodb adapter is built in its own lane and replaces this file."""

from __future__ import annotations

from .base import Fetch, Outcome


async def lookup(query: str, fetch: Fetch) -> Outcome:
    raise NotImplementedError("paleobiodb")
