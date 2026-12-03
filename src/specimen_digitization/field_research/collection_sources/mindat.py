"""Mindat's documented mineral search, awaiting permission to use an API key.

The caller sends and records the request. A partial page cannot decide a name,
and a text search result answers it only when the names agree after folding.
"""

from __future__ import annotations

import unicodedata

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

URL = "https://api.mindat.org/v1/geomaterials/"
FIELDS = "id,name,entrytype,entrytype_text,ima_status,mindat_formula,ima_formula,synid,varietyof"
ENTRY_TYPES = (
    "mineral",
    "synonym",
    "variety",
    "mixture",
    "series",
    "grouplist",
    "polytype",
    "rock",
    "commodity",
)


def _candidate(row: object) -> Candidate | None:
    """Read the selected MineralList fields without inventing an accepted name."""
    if not isinstance(row, dict):
        raise Unreadable("mineral is not an object")
    record_id, name, entrytype = row.get("id"), row.get("name"), row.get("entrytype")
    if type(record_id) is not int or record_id <= 0:
        raise Unreadable("mineral id is not a positive integer")
    if "name" not in row or (name is not None and not isinstance(name, str)):
        raise Unreadable("mineral name is not text or null")
    if type(entrytype) is not int or not 0 <= entrytype < len(ENTRY_TYPES):
        raise Unreadable("unknown entry type")
    text = row.get("entrytype_text", "")
    formula, ima_formula = row.get("mindat_formula", ""), row.get("ima_formula", "")
    if not all(isinstance(value, str) for value in (text, formula, ima_formula)):
        raise Unreadable("mineral description is not text")
    statuses = row.get("ima_status")
    if not isinstance(statuses, list) or any(
        not isinstance(value, str) for value in statuses
    ):
        raise Unreadable("IMA status is not a list of text")
    if "synid" in row and type(row["synid"]) is not int:
        raise Unreadable("synonym id is not an integer")
    variety = row.get("varietyof")
    if variety is not None and type(variety) is not int:
        raise Unreadable("variety id is not an integer or null")
    details = [
        value for value in (formula or ima_formula, ", ".join(statuses)) if value
    ]
    accepted_id = None
    if entrytype == 1 and "synid" in row:
        accepted_id = str(row["synid"])
        details.append(f"synonym of mindat:{accepted_id}")
    if entrytype == 2 and variety is not None:
        details.append(f"variety of mindat:{variety}")
    if name is None:
        return None
    if not name.strip():
        raise Unreadable("mineral name is empty")
    return Candidate(
        name=name,
        record_id=str(record_id),
        url=f"https://www.mindat.org/min-{record_id}.html",
        kind=text or ENTRY_TYPES[entrytype],
        detail="; ".join(details) or None,
        accepted_id=accepted_id,
    )


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Ask once for one mineral or rock name, refusing wildcard searches first."""
    name = unicodedata.normalize("NFC", query).strip()
    if not any(character.isalpha() for character in name) or any(
        not (character.isalpha() or character in " -'’") for character in name
    ):
        return Outcome(
            LookupStatus.POLICY,
            f"Mindat takes one mineral or rock name in letters, spaces, hyphens and apostrophes "
            f"without wildcards, asked {query!r}; nothing was sent",
        )
    status, body = await fetch(URL, {"name": name, "fields": FIELDS, "format": "json"})
    if status != 200:
        return malformed("Mindat")
    answer = read_json(body)
    if not isinstance(answer, dict):
        raise Unreadable("mineral page is not an object")
    count, rows = answer.get("count"), answer.get("results")
    if (
        type(count) is not int
        or count < 0
        or not isinstance(rows, list)
        or count < len(rows)
    ):
        raise Unreadable("mineral count or results are invalid")
    if "next" not in answer or (
        answer["next"] is not None and not isinstance(answer["next"], str)
    ):
        raise Unreadable("next page is not text or null")
    candidates = []
    for row in rows:
        candidate = _candidate(row)
        if candidate is not None and fold(candidate.name) == fold(name):
            candidates.append(candidate)
    if answer["next"] is not None or count > len(rows):
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"Mindat's answer for {name!r} is incomplete and cannot decide the name",
            tuple(candidates[:MAX_CANDIDATES]),
        )
    if not candidates:
        return Outcome(
            LookupStatus.NO_MATCH, f"Mindat holds no exact name match for {name!r}"
        )
    if len(candidates) > 1:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"Mindat holds {len(candidates)} records named {name!r}",
            tuple(candidates[:MAX_CANDIDATES]),
        )
    candidate = candidates[0]
    return Outcome(
        LookupStatus.SUCCESS,
        f"Mindat holds {candidate.name} (mindat:{candidate.record_id}), {candidate.kind}, "
        f"for {name!r}",
        (candidate,),
    )
