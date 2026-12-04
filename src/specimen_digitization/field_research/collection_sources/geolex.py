"""USGS Geolex unit names and usages, optionally narrowed by a US state.

The search drops lithology words, so its returned units must still answer the
label's full name. A partial page cannot settle a name even with one match.
"""

from __future__ import annotations

from urllib.parse import urlsplit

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

SEARCH = "https://ngmdb.usgs.gov/connect/apiv1/geolex/units/"
_STATE_NAMES = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}
STATES = {
    fold(value): code for code, name in _STATE_NAMES.items() for value in (code, name)
}


async def lookup(query: str, fetch: Fetch) -> Outcome:
    """Ask once for the unit name and decide only on complete, exact answers."""
    parts = query.split(",")
    name = parts[0].strip()
    state = STATES.get(fold(parts[1])) if len(parts) == 2 else None
    if not name or len(parts) > 2 or (len(parts) == 2 and state is None):
        return Outcome(
            LookupStatus.POLICY,
            f"USGS Geolex cannot read {query!r} as a unit name with an optional US state; "
            "nothing was sent",
        )
    status, body = await fetch(SEARCH, {"units_in": name, "format": "json"})
    asked = f"{name}, {state}" if state else name
    if status != 200:
        return malformed("USGS Geolex")
    try:
        return _answer(asked, name, state, read_json(body))
    except Unreadable:
        return malformed("USGS Geolex")


def _answer(asked: str, name: str, state: str | None, data: object) -> Outcome:
    """Read every returned unit before choosing, so an unreadable row is never skipped."""
    if not isinstance(data, dict):
        raise Unreadable("not a Geolex search")
    count, rows, next_page = data.get("count"), data.get("results"), data.get("next")
    if (
        type(count) is not int
        or count < 0
        or not isinstance(rows, list)
        or count < len(rows)
        or (next_page is not None and not isinstance(next_page, str))
    ):
        raise Unreadable("not a Geolex result page")
    found = []
    for row in rows:
        candidate, unit_name, usages = _unit(row)
        if _answers(fold(name), state, unit_name, usages):
            found.append(candidate)
    candidates = tuple(found[:MAX_CANDIDATES])
    if next_page is not None or count > len(rows):
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"USGS Geolex returned an incomplete answer for {asked} "
            f"({len(rows)} of {count} units returned)",
            candidates,
        )
    if not found:
        return Outcome(
            LookupStatus.NO_MATCH,
            f"USGS Geolex returned {len(rows)} units for {asked} and none answers that name",
        )
    if len(found) > 1:
        return Outcome(
            LookupStatus.AMBIGUOUS,
            f"USGS Geolex holds {len(found)} units answering {asked}",
            candidates,
        )
    item = found[0]
    return Outcome(
        LookupStatus.SUCCESS,
        f"USGS Geolex holds {item.name} (geolex:{item.record_id}), "
        f"a lithostratigraphic unit answering {asked}",
        candidates,
    )


def _answers(
    asked: str, state: str | None, unit_name: str, usages: list[tuple[str, set[str]]]
) -> bool:
    """Whether a unit answers the name asked (folded) in the state asked. The name
    answers by the unit's own name or by one of its usages ("Jeffersonville Limestone").
    A state must be one the answering usage is recorded in; a name that answers by the
    unit's own name may take the state of any of its usages."""
    if asked == unit_name:
        return state is None or any(state in codes for _, codes in usages)
    return any(asked == usage and (state is None or state in codes) for usage, codes in usages)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Unreadable("expected nonempty text")
    return value


def _texts(value: object) -> list[str]:
    if not isinstance(value, list):
        raise Unreadable("expected a list of text")
    return [_text(item) for item in value]


def _unit(row: object) -> tuple[Candidate, str, list[tuple[str, set[str]]]]:
    """Keep the source's ages, usages, states and remarks in their recorded order."""
    if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
        raise Unreadable("expected a Geolex unit id")
    name, url = _text(row.get("unit_name")), _text(row.get("url"))
    try:
        public = urlsplit(url)
    except ValueError:
        raise Unreadable("invalid Geolex public URL") from None
    if (
        public.scheme != "https"
        or public.hostname != "ngmdb.usgs.gov"
        or not public.path.startswith("/Geolex/")
    ):
        raise Unreadable("not a Geolex public URL")
    detail = _texts(row.get("age_description"))
    usages = row.get("usages")
    if not isinstance(usages, list):
        raise Unreadable("expected Geolex usages")
    read: list[tuple[str, set[str]]] = []
    for item in usages:
        if not isinstance(item, dict):
            raise Unreadable("expected a Geolex usage")
        usage, codes = _text(item.get("usage")), _texts(item.get("states"))
        read.append((fold(usage), set(codes)))
        detail.append(f"{usage} ({', '.join(codes)})" if codes else usage)
    detail.extend(_texts(row.get("nomenclature_remarks")))
    return (
        Candidate(
            name, str(row["id"]), url, "lithostratigraphic unit", "; ".join(detail)
        ),
        fold(name),
        read,
    )
