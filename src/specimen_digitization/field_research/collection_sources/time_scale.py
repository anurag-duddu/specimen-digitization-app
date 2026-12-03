"""The museum's two fixed chronostratigraphic tables, looked up without a request.

GSA's 2022 chart takes precedence over GeoWhen's regional and obsolete names.
The stored evidence identifies the bundled bytes as well as the rows matched.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TypedDict, cast

from specimen_digitization.application.domain import LookupStatus

from .base import MAX_CANDIDATES, Candidate, Fetch, Outcome, fold


class Interval(TypedDict):
    """One named interval transcribed from its recorded origin."""

    id: str
    name: str
    rank: str
    base_ma: float
    top_ma: float
    parent: str | None
    origin: str


_DATA_BYTES = Path(__file__).with_name("time_scale.json").read_bytes()
_DATA = json.loads(_DATA_BYTES)
DATASET_VERSION: str = _DATA["version"]
DATASET_SHA256 = hashlib.sha256(_DATA_BYTES).hexdigest()
_INTERVALS = tuple(cast(list[Interval], _DATA["intervals"]))
_ORIGINS = {origin["id"]: origin for origin in _DATA["origins"]}
_NAME = "GSA Geologic Time Scale v. 6.0 and GeoWhen"


def _matches(query: str, row: Interval) -> bool:
    """Compare the name, allowing series wording only for GSA epochs."""
    name = fold(row["name"])
    if query == name:
        return True
    if row["origin"] == "gsa-v6.0" and row["rank"] == "epoch":
        for series, epoch in (("lower ", "early "), ("upper ", "late ")):
            if query.startswith(series) and name.startswith(epoch):
                return query.removeprefix(series) == name.removeprefix(epoch)
    return False


def _candidate(row: Interval, query: str) -> Candidate:
    """Show only the ages and context the chosen origin supplies."""
    origin = _ORIGINS[row["origin"]]
    parts = [f"{row['base_ma']:g}-{row['top_ma']:g} Ma"]
    if row["parent"] is not None:
        parts.append(f"in {row['parent']}")
    parts.append(origin["title"])
    if row["origin"] == "geowhen-2005":
        parts.append("regional or obsolete names included")
    if query != fold(row["name"]):
        parts.append("series and epoch name the same interval")
    return Candidate(
        name=row["name"], record_id=row["id"], url=origin["url"],
        kind=row["rank"], detail="; ".join(parts),
    )


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Find an interval locally, preferring GSA and never calling fetch."""
    searched = fold(query)
    record: dict[str, object] = {
        "dataset": DATASET_VERSION, "dataset_sha256": DATASET_SHA256, "rows": [],
    }
    if len(query) > 100 or not searched:
        return Outcome(
            LookupStatus.POLICY,
            f"{_NAME} takes one interval name of 1 to 100 characters; nothing was sent",
            record=record,
        )
    rows = [row for row in _INTERVALS if row["origin"] == "gsa-v6.0" and _matches(searched, row)]
    if not rows:
        rows = [
            row for row in _INTERVALS
            if row["origin"] == "geowhen-2005" and fold(row["name"]) == searched
        ]
    record["rows"] = rows
    candidates = tuple(_candidate(row, searched) for row in rows[:MAX_CANDIDATES])
    if not rows:
        return Outcome(
            LookupStatus.NO_MATCH, f"{_NAME} holds no interval named {query!r}", record=record,
        )
    if len(rows) > 1:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"{_NAME} holds {len(rows)} intervals answering {query!r}", candidates, record,
        )
    row = rows[0]
    return Outcome(
        LookupStatus.SUCCESS,
        f"{_NAME} answers {query!r} with {row['name']} ({row['id']}), {row['rank']}",
        candidates, record,
    )
