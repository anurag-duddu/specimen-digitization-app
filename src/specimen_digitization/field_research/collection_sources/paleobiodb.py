"""Paleobiology Database names, with an explicit genus fallback for missing species.

Only a folded name match can decide a name; a broader genus never confirms it.
Requests go through the harness so every answer remains stored as evidence.
"""

from __future__ import annotations

import re
from dataclasses import replace

from specimen_digitization.application.domain import LookupStatus

from .base import (
    MAX_CANDIDATES,
    Candidate,
    Fetch,
    Outcome,
    Unreadable,
    fold,
    malformed,
    read_json,
)

SOURCE = "Paleobiology Database"
API = "https://paleobiodb.org/data1.2/taxa/list.json"
PUBLIC = "https://paleobiodb.org/classic/basicTaxonInfo?taxon_no="
TAXON_ID = re.compile(r"txn:[1-9][0-9]*")
RANKS = {
    2: "subspecies", 3: "species", 4: "subgenus", 5: "genus", 6: "subtribe",
    7: "tribe", 8: "subfamily", 9: "family", 10: "superfamily", 11: "infraorder",
    12: "suborder", 13: "order", 14: "superorder", 15: "infraclass", 16: "subclass",
    17: "class", 18: "superclass", 19: "subphylum", 20: "phylum", 21: "superphylum",
    22: "subkingdom", 23: "kingdom", 25: "unranked clade", 26: "informal",
}
TEXT_KEYS = ("att", "tdf", "acc", "acn", "phl", "cll", "odl", "fml", "ext")


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Look up the written name, then its genus once if a species is not held."""
    words = query.split()
    if not 1 <= len(words) <= 3 or not all(_word(word) for word in words):
        return Outcome(
            LookupStatus.POLICY,
            f"The {SOURCE} takes a scientific name without its author, of one to three "
            f"words, rather than {query!r}; nothing was sent",
        )
    status, body = await fetch(API, {"name": query, "show": "attr,class"})
    try:
        matches = _matching(status, body, query)
    except Unreadable:
        return malformed(SOURCE)
    if len(matches) == 1:
        item = matches[0]
        return Outcome(
            LookupStatus.SUCCESS,
            f"The {SOURCE} holds {item.name} ({item.record_id}), {item.kind}, for {query}",
            matches,
        )
    if matches:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"The {SOURCE} holds {len(matches)} records named {query}",
            matches[:MAX_CANDIDATES],
        )
    if len(words) == 1:
        return Outcome(LookupStatus.NO_MATCH, f"The {SOURCE} holds no record of {query}")

    genus = words[0]
    status, body = await fetch(API, {"name": genus, "show": "attr,class"})
    try:
        broader = _matching(status, body, genus)
    except Unreadable:
        return malformed(SOURCE)
    candidates = tuple(replace(item, fallback=True) for item in broader[:MAX_CANDIDATES])
    if candidates:
        held = ", ".join(f"{item.name} ({item.record_id})" for item in candidates)
        note = (
            f"The {SOURCE} holds no record of the species asked, {query}, but holds its "
            f"genus {held}; the genus does not confirm the species"
        )
    else:
        note = f"The {SOURCE} holds no record of {query} or its genus {genus}"
    return Outcome(LookupStatus.NO_MATCH, note, candidates)


def _word(word: str) -> bool:
    """Accept letters and hyphens, or a single letter followed by a period."""
    if len(word) == 2 and word[0].isalpha() and word[1] == ".":
        return True
    return all(part.isalpha() for part in word.split("-"))


def _matching(status: int, body: bytes, query: str) -> tuple[Candidate, ...]:
    """Read every returned row before deciding, so unreadable rows cannot vanish."""
    if status != 200:
        raise Unreadable(f"PBDB answered HTTP {status}")
    data = read_json(body)
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise Unreadable("PBDB records must be a list")
    records = tuple(_candidate(row) for row in data["records"])
    return tuple(item for item in records if fold(item.name) == fold(query))


def _candidate(row: object) -> Candidate:
    """Keep the source's id, rank, classification and accepted name without inference."""
    if not isinstance(row, dict):
        raise Unreadable("PBDB record must be an object")
    oid, name, rank = row.get("oid"), row.get("nam"), row.get("rnk")
    if (
        not isinstance(oid, str) or TAXON_ID.fullmatch(oid) is None
        or not isinstance(name, str) or not name.strip()
        or not isinstance(rank, int) or isinstance(rank, bool)
    ):
        raise Unreadable("PBDB record needs a taxon id, name and rank code")
    if any(key in row and not isinstance(row[key], str) for key in TEXT_KEYS):
        raise Unreadable("PBDB record text must be strings")
    if "ext" in row and row["ext"] not in ("0", "1"):
        raise Unreadable("PBDB extinction flag must be 0 or 1")
    if "acc" in row and TAXON_ID.fullmatch(row["acc"]) is None:
        raise Unreadable("PBDB accepted id must be a taxon id")
    accepted_name = accepted_id = None
    parts: list[str] = []
    if row.get("tdf") and row.get("acn") and row["acn"] != name:
        if not row.get("acc"):
            raise Unreadable("PBDB accepted name needs its taxon id")
        accepted_name, accepted_id = row["acn"], row["acc"]
        parts.append(f"{row['tdf']} {accepted_name}")
    if row.get("att"):
        parts.append(row["att"])
    classification = " > ".join(row[key] for key in ("phl", "cll", "odl", "fml") if row.get(key))
    if classification:
        parts.append(classification)
    if "ext" in row:
        parts.append("extinct" if row["ext"] == "0" else "extant")
    return Candidate(
        name=name,
        record_id=oid,
        url=PUBLIC + oid.removeprefix("txn:"),
        kind=RANKS.get(rank, f"rank code {rank}"),
        detail="; ".join(parts) or None,
        accepted_name=accepted_name,
        accepted_id=accepted_id,
    )
