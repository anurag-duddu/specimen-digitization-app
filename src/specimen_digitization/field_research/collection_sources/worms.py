"""WoRMS names and the valid names they point to.

One exact-name request; when the one record found is not accepted and points to a
valid name (valid_AphiaID), one more request reads that record, because WoRMS's valid
name need not be an accepted one: "Lucina edentula" points to Anodontia edentula
(605402), whose own status was "nomen dubium" when recorded on 2026-12-03.
"""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import quote

from specimen_digitization.application.domain import LookupStatus

from .base import MAX_CANDIDATES, Candidate, Fetch, Outcome, Unreadable, fold, read_json

API = "https://www.marinespecies.org/rest/AphiaRecordsByName/"
RECORD = "https://www.marinespecies.org/rest/AphiaRecordByAphiaID/"
PAGE = "https://www.marinespecies.org/aphia.php?p=taxdetails&id="
CLASSIFICATION = ("kingdom", "phylum", "class", "order", "family")


def _name_allowed(name: str) -> bool:
    """A scientific name has up to four words and no author punctuation."""
    words = name.split(" ")
    return 1 <= len(words) <= 4 and all(
        (len(word) == 2 and word[0].isalpha() and word[1] == ".")
        or all(part.isalpha() for part in word.split("-"))
        for word in words
    )


def _text(row: dict[str, object], key: str, *, required: bool = False) -> str | None:
    """Read text without turning a wrong field type into missing evidence."""
    value = row.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise Unreadable(f"WoRMS {key} is not readable text")
    return value


def _candidate(row: object) -> tuple[Candidate, str]:
    """Keep the returned name's identity, even when WoRMS points to another name."""
    if not isinstance(row, dict):
        raise Unreadable("WoRMS record is not an object")
    aphia_id = row.get("AphiaID")
    if type(aphia_id) is not int or aphia_id <= 0:
        raise Unreadable("WoRMS AphiaID is not a positive integer")
    name = _text(row, "scientificname", required=True)
    rank = _text(row, "rank", required=True)
    status = _text(row, "status", required=True)
    authority = _text(row, "authority")
    classification = [_text(row, key) for key in CLASSIFICATION]
    valid_id = row.get("valid_AphiaID")
    if valid_id is not None and (type(valid_id) is not int or valid_id <= 0):
        raise Unreadable("WoRMS valid_AphiaID is not a positive integer")
    valid_name = _text(row, "valid_name")
    accepted_name = accepted_id = None
    if status != "accepted" and valid_id is not None and valid_id != aphia_id:
        if valid_name is None:
            raise Unreadable("WoRMS accepted-name pointer has no name")
        accepted_name, accepted_id = valid_name, str(valid_id)
    parts = [authority, f"status: {status}", " > ".join(filter(None, classification))]
    # Required text has already been checked; these assertions narrow its type.
    assert name is not None and status is not None
    return Candidate(
        name=name,
        record_id=str(aphia_id),
        url=PAGE + str(aphia_id),
        kind=rank,
        detail="; ".join(part for part in parts if part),
        accepted_name=accepted_name,
        accepted_id=accepted_id,
    ), status


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Ask once for a name and decide only on records whose names fold equally."""
    name = " ".join(query.split())
    if not _name_allowed(name):
        return Outcome(
            LookupStatus.POLICY,
            f"WoRMS needs a scientific name without its author for {query!r}; nothing was sent",
        )
    status, body = await fetch(
        API + quote(name, safe=""), {"like": "false", "marine_only": "false"}
    )
    if status == 204:
        return Outcome(LookupStatus.NO_MATCH, f"WoRMS holds no record of {name}")
    rows = read_json(body)
    if not isinstance(rows, list):
        raise Unreadable("WoRMS name answer is not a list")
    matches = []
    for row in rows:
        candidate, taxon_status = _candidate(row)
        if fold(candidate.name) == fold(name):
            matches.append((candidate, taxon_status))
    if not matches:
        return Outcome(LookupStatus.NO_MATCH, f"WoRMS holds no record of {name}")
    if len(matches) > 1:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"WoRMS holds {len(matches)} records named {name}",
            tuple(candidate for candidate, _ in matches[:MAX_CANDIDATES]),
        )
    candidate, taxon_status = matches[0]
    note = (
        f"WoRMS holds {name} (worms:{candidate.record_id}), "
        f"{candidate.kind}, {taxon_status}"
    )
    if candidate.accepted_name and candidate.accepted_id:
        valid = await _valid_status(candidate.accepted_id, fetch)
        said = f"whose own status is {valid}" if valid else "of which WoRMS holds no record"
        note += (
            f", and points to its valid name {candidate.accepted_name} "
            f"(worms:{candidate.accepted_id}), {said}"
        )
        candidate = replace(
            candidate,
            detail="; ".join(
                part for part in (candidate.detail, f"valid name's own status: {valid or 'no record'}") if part
            ),
        )
    return Outcome(LookupStatus.SUCCESS, note, (candidate,))


async def _valid_status(aphia_id: str, fetch: Fetch) -> str | None:
    """The status WoRMS gives the record a name points to, or None when it holds no
    such record (204)."""
    status, body = await fetch(RECORD + aphia_id, {})
    if status == 204:
        return None
    row = read_json(body)
    if not isinstance(row, dict) or type(row.get("AphiaID")) is not int or row["AphiaID"] != int(aphia_id):
        raise Unreadable("WoRMS valid record is not the record asked")
    return _text(row, "status", required=True)
