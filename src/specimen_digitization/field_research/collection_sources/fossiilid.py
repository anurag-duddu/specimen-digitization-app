"""The SARV public API behind fossiilid.info, read by an exact scientific name.

The tool sends and stores the requests. A genus offered for an absent species
is a fallback only, and an incomplete page cannot settle the name asked.
"""

from __future__ import annotations

from dataclasses import replace

from specimen_digitization.application.domain import LookupStatus

from .base import MAX_CANDIDATES, Candidate, Fetch, Outcome, Unreadable, fold, malformed, read_json

API = "https://rwapi.geoloogia.info/api/v1/public/taxa/"


def _word(word: str) -> bool:
    """A scientific-name word, including an initial or an internal hyphen."""
    if len(word) == 2 and word[0].isalpha() and word[1] == ".":
        return True
    return all(part.isalpha() for part in word.split("-"))


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Find the name asked, with at most one separate genus fallback request."""
    words = query.split()
    name = " ".join(words)
    if not 1 <= len(words) <= 3 or not all(_word(word) for word in words):
        return Outcome(
            LookupStatus.POLICY,
            f"fossiilid.info cannot look up {query!r} as a scientific name without its author; "
            "nothing was sent",
        )

    candidates, incomplete = await _search(name, fetch)
    if candidates is None:
        return malformed("fossiilid.info")
    if incomplete:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"fossiilid.info returned an incomplete answer for {name}",
            candidates[:MAX_CANDIDATES],
        )
    if len(candidates) > 1:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"fossiilid.info holds {len(candidates)} records of {name}",
            candidates[:MAX_CANDIDATES],
        )
    if candidates:
        item = candidates[0]
        detail = f", {item.detail}" if item.detail else ""
        return Outcome(
            LookupStatus.SUCCESS,
            f"fossiilid.info holds {name} (fossiilid:{item.record_id}){detail}",
            candidates,
        )

    note = f"fossiilid.info holds no record of {name}"
    if len(words) == 1:
        return Outcome(LookupStatus.NO_MATCH, note)

    genus, incomplete = await _search(words[0], fetch)
    if genus is None:
        return malformed("fossiilid.info")
    fallbacks = tuple(replace(item, fallback=True) for item in genus[:MAX_CANDIDATES])
    if incomplete:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"{note}, and its answer for the genus {words[0]} is incomplete",
            fallbacks,
        )
    if genus:
        held = ", ".join(f"{item.name} (fossiilid:{item.record_id})" for item in fallbacks)
        note += f", but holds its genus {held}, which does not confirm {name}"
    else:
        note += f" or its genus {words[0]}"
    return Outcome(LookupStatus.NO_MATCH, note, fallbacks)


async def _search(name: str, fetch: Fetch) -> tuple[tuple[Candidate, ...] | None, bool]:
    """Read one answer without following a page or swallowing a fetch failure."""
    status, body = await fetch(API, {"name": name, "format": "json"})
    if status != 200:
        return None, False
    try:
        return _read(body, name)
    except Unreadable:
        return None, False


def _read(body: bytes, name: str) -> tuple[tuple[Candidate, ...], bool]:
    """Validate the whole page before comparing its records with the name asked."""
    data = read_json(body)
    if not isinstance(data, dict) or not {"count", "next", "results"} <= data.keys():
        raise Unreadable("not a SARV taxa page")
    count, next_page, rows = data["count"], data["next"], data["results"]
    if (
        type(count) is not int
        or count < 0
        or not isinstance(rows, list)
        or count < len(rows)
        or (next_page is not None and (not isinstance(next_page, str) or not next_page.strip()))
    ):
        raise Unreadable("invalid SARV pagination")
    candidates = tuple(_candidate(row) for row in rows)
    matches = tuple(item for item in candidates if fold(item.name) == fold(name))
    return matches, next_page is not None or count > len(rows)


def _candidate(row: object) -> Candidate:
    """Keep SARV's rank as an id, since this answer supplies no rank name."""
    keys = {"id", "name", "author_year", "rank", "is_valid", "is_fossil", "pbdb_id"}
    if not isinstance(row, dict) or not keys <= row.keys():
        raise Unreadable("not a SARV taxon")
    record_id, name = row["id"], row["name"]
    author, rank, pbdb = row["author_year"], row["rank"], row["pbdb_id"]
    if (
        type(record_id) is not int
        or record_id <= 0
        or not isinstance(name, str)
        or not name.strip()
        or (author is not None and not isinstance(author, str))
        or (rank is not None and (type(rank) is not int or rank <= 0))
        or type(row["is_valid"]) is not bool
        or type(row["is_fossil"]) is not bool
        or (pbdb is not None and (
            not isinstance(pbdb, str) or (pbdb != "" and not (pbdb.isascii() and pbdb.isdigit()))
        ))
    ):
        raise Unreadable("invalid SARV taxon fields")
    detail = [author] if author else []
    if rank is not None:
        detail.append(f"SARV rank id {rank}")
    if not row["is_valid"]:
        detail.append("not valid in SARV")
    if row["is_fossil"]:
        detail.append("fossil")
    if pbdb:
        detail.append(f"PBDB txn:{pbdb}")
    return Candidate(
        name=name,
        record_id=str(record_id),
        url=f"https://fossiilid.info/{record_id}",
        detail="; ".join(detail) or None,
    )
