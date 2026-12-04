"""A label's reading units: its text cut at logical breaks, one judgement of the image each.

The record of FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md section 3, "What each unit holds",
stored on the run (`Run.reading_units`, one entry per label). Work package 1.1 of
docs/execution/units/PLAN.md stores and carries the record; work package 1.2's first pass
(application/first_pass.py) makes it. Nothing here settles a field.

The models check what a unit says about itself. Section 3's tiling and range checks need the
readings' whole texts: `problems` makes them on a label's units against its readings, for the
first pass's answer, the workflow's step and the integrity check of a stored run.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# What the image shows at a unit when it names no reader's text (section 3, `image`).
UNCERTAIN = "uncertain"
NOT_VISIBLE = "not visible"
# The key of a person's transcript among the readers of its label's units, when a person
# decided the label's text (application/api.py, a transcription decision).
PERSON = "person"

# The first-pass path a run records (domain.Run.first_pass_path). Every new run records UNITS.
# A run the old first pass processed, which WP 1.8 of docs/execution/units/PLAN.md removed,
# holds OLD, the default of a stored run without the key, until it is reopened and moved to
# the units path (workflow.move_to_units).
OLD, UNITS = "old", "units"

Line = Annotated[int, Field(ge=1)]

# The roles of a field's parts (section 3, `role`), by field: a scientific name's, which only the
# taxon holds, and a date's, which the three date fields share (plan WP 2.4).
NAME_ROLES = ("genus", "species", "author")
DATE_ROLES = ("day", "month", "year")
PART_ROLES = {"taxon": NAME_ROLES, "date_visited_from": DATE_ROLES, "date_visited_to": DATE_ROLES,
    "date_identified": DATE_ROLES}


def declared_profile_for_run(run):
    """The declared schema in the pinned snapshot, or None on the legacy path.

    The runtime Profile holds execution settings; CollectionProfile holds the declared
    schema. A caller already carrying the latter may use it directly.
    """
    snapshot = getattr(run, "profile_snapshot", None) or {}
    if snapshot.get("fields"):
        from .collection_profiles import CollectionProfile

        profile = CollectionProfile.model_validate(snapshot, context={"persisted_snapshot": True})
        return profile if profile.declares_fields else None
    profile = run.profile
    return profile if getattr(profile, "declares_fields", False) else None


def part_roles(profile):
    """The parts a profile carries: declared schemas retain only their shared date keys."""
    if profile is not None and profile.declares_fields:
        return {field.key: DATE_ROLES for field in profile.fields
                if field.kind == "shared" and field.key in ("date_visited_from", "date_visited_to")}
    return PART_ROLES


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UnitText(_Record):
    """What one reader wrote at a unit, and where in that reader's text.

    `start` and `end` are Python string indices into the reader's text, so they count code points,
    not UTF-16 code units: `text` is `reading[start:end]`. A reader that wrote nothing at the unit
    has an empty `text`, with `start` equal to `end`.
    """

    text: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def spans_its_text(self):
        if self.end - self.start != len(self.text):
            raise ValueError("A unit's text spans exactly end - start code points")
        return self


class ReadingUnit(_Record):
    """One unit of a label: the keys of section 3's table."""

    # "<label>:<n>", n counting from 1 in reading order.
    id: str
    label: str = Field(min_length=1)
    # The first and last line the unit covers, counting from 1; a unit may cross a line.
    lines: tuple[Line, Line]
    # Each reader's text here, keyed by reading; every unit of a label names the same readings.
    readers: dict[str, UnitText] = Field(min_length=1)
    # One reader's text, `uncertain` or `not visible`: a judgement of the image, never a text no
    # reader wrote.
    image: str
    # The first pass's own interpretation; may be text no reader wrote, never a literal.
    means: str = ""
    # The part of a field's value this unit is, when it is one.
    role: Literal["", "genus", "species", "author", "day", "month", "year"] = ""
    # The fields this unit could belong to, most likely first: advice only.
    fields: list[str] = Field(default_factory=list)
    note: str = ""

    @field_validator("lines")
    @classmethod
    def in_order(cls, lines):
        if lines[0] > lines[1]:
            raise ValueError("A unit's first line comes before its last")
        return lines

    @field_validator("readers")
    @classmethod
    def keyed(cls, readers):
        if any(not key for key in readers):
            raise ValueError("Every reader at a unit has a key")
        return readers

    @field_validator("fields")
    @classmethod
    def distinct(cls, fields):
        if any(not field for field in fields) or len(set(fields)) != len(fields):
            raise ValueError("A unit names each field once")
        return fields

    @model_validator(mode="after")
    def names_a_reading(self):
        # A reader's non-empty text here, uncertain or not visible.
        if self.image not in {UNCERTAIN, NOT_VISIBLE} | {
            reading.text for reading in self.readers.values() if reading.text
        }:
            raise ValueError(
                "The image names one reader's non-empty text, uncertain or not visible"
            )
        return self


class ReadingUnits(_Record):
    """One label's units, in reading order. An empty list is refused."""

    label: str = Field(min_length=1)
    units: list[ReadingUnit] = Field(min_length=1)

    @model_validator(mode="after")
    def numbered(self):
        for number, unit in enumerate(self.units, 1):
            if unit.label != self.label or unit.id != f"{self.label}:{number}":
                raise ValueError("A label's units are <label>:1, <label>:2, ... in reading order")
        readers = set(self.units[0].readers)
        if any(set(unit.readers) != readers for unit in self.units):
            raise ValueError("Every unit of a label names the label's same readers")
        return self


# Section 3, "What code checks on every answer": the range. A range is a number or a date, a
# joiner, then a number or a date of the same kind. The token rules (WP 1.2's decision):
# - A value is digits, or a Roman month (I to XII, in capitals), and further such parts joined
#   by ".", "/" or ",": "6400", "1,200", "1.5", "15.VII.1968", "7/15/68". It starts and ends at a
#   word's edge, so no part of a letter-digit code ("1a2", "B12") is one.
# - A sign ("+", "-" or the minus sign) belongs to a value only before a digit at the start of a
#   token: "-20" is a value, so "6400 -7000" is two values and no range.
# - A joiner is a hyphen or an en dash, with or without white space around it, or one of the
#   words "to", "bis", "au" and "a" standing alone between white space.
# - A value with a Roman month is a date, any other a number. The same kind: two numbers, two
#   dates, or a number and a date that starts with a number (a day range: "12-15.VII.1968").
# - Values joined in a chain are one range ("10-6-78" in a slide code).
# A line-end hyphen inside a word ("Mos-\nsy") joins letters, never values, so it is no range.
_MONTH = r"(?:XII|XI|IX|X|VIII|VII|VI|IV|V|III|II|I)"
_PART = rf"(?:\d+|{_MONTH})"
_VALUE = re.compile(
    rf"(?:(?<!\S)[+\-\u2212](?=\d))?(?<!\w){_PART}(?:[./,]{_PART})*(?!\w)"
)
_JOINER = re.compile(r"\s*[-\u2013]\s*|\s+(?:to|bis|au|a)\s+", re.IGNORECASE)
_DATE = re.compile(rf"(?<![A-Z]){_MONTH}(?![A-Z])")


def _kind(value: str) -> str:
    return "date" if _DATE.search(value) else "number"


def _same_kind(left: str, right: str) -> bool:
    kinds = _kind(left), _kind(right)
    return kinds[0] == kinds[1] or (
        kinds == ("number", "date") and right.lstrip("+-\u2212")[:1].isdigit()
    )


def range_spans(text: str) -> list[tuple[int, int]]:
    """Each range in a reading as [start, end) code-point offsets, in reading order."""
    values = list(_VALUE.finditer(text))
    spans: list[list[int]] = []
    for left, right in zip(values, values[1:]):
        if _JOINER.fullmatch(text, left.end(), right.start()) and _same_kind(
            left.group(), right.group()
        ):
            if spans and spans[-1][1] == left.end():
                spans[-1][1] = right.end()
            else:
                spans.append([left.start(), right.end()])
    return [(start, end) for start, end in spans]


def splits_a_range(text: str, end: int, start: int) -> bool:
    """Whether a boundary between two units, from `end` (where the first ends) to `start`
    (where the next begins), lies inside a range of the reading `text`."""
    return any(low < end and start < high for low, high in range_spans(text))


def problems(units: ReadingUnits, readings: dict[str, str], *, profile=None) -> list[str]:
    """Why a label's units fail section 3's checks against its readings, by reading key.

    Tiling: every unit names exactly the label's readings; each reading's units, in order,
    cover every character of it, with only white space before, between and after them; and a
    unit holds some reader's text. Range: no unit ends inside a range of any reading.
    With a declared CollectionProfile, advice names only its fields and their part roles.
    """
    if set(units.units[0].readers) != set(readings):
        return ["the units do not name exactly the label's readings"]
    found = []
    for key, text in readings.items():
        cursor, previous = 0, None
        for unit in units.units:
            span = unit.readers[key]
            if (
                span.start < cursor
                or span.end > len(text)
                or text[span.start : span.end] != span.text
                or text[cursor : span.start].strip()
            ):
                found.append(f"{unit.id} does not go on in reading {key} where the unit before ended")
                break
            if previous is not None and splits_a_range(text, previous.end, span.start):
                found.append(f"{unit.id} begins inside a range of reading {key}")
            cursor, previous = span.end, span
        else:
            if text[cursor:].strip():
                found.append(f"the units do not cover the end of reading {key}")
    found += [
        f"{unit.id} holds no reader's text"
        for unit in units.units
        if not any(span.text for span in unit.readers.values())
    ]
    if profile is not None and profile.declares_fields:
        keys = tuple(field.key for field in profile.fields)
        roles = part_roles(profile)
        for unit in units.units:
            if unknown := [key for key in unit.fields if key not in keys]:
                found.append(f"{unit.id}: {', '.join(unknown)} is not a field key")
            allowed = {role for key in (unit.fields or keys) for role in roles.get(key, ())}
            if unit.role and unit.role not in allowed:
                found.append(f"{unit.id}: {unit.role} is not a part role for its fields")
    return found
