"""The specimen ontology: specimen.yaml, loaded, validated and rendered.

The conceptual model of this collection's labels is one file, readable by
people and by code (docs/product-requirements/
FIRST_PASS_UNITS_AND_SPECIMEN_ONTOLOGY.md section 5). Version 1.0 (plan WP 1.0)
holds the things, the profile's 20 fields with their Darwin Core terms, the
label notations with every reading each allows, the fields a kind of unit
could belong to, and the questions no source settles. Version 2.0 (plan WP 2.1)
adds the rules, each with its Darwin Core term and how it is checked (code, a
model, or not yet), the statements that are not rules, and the highest-point
table from Wikidata. Plan WP 2.2 gives each rule its instruction (what a model
does under it) and the fields and models it concerns, and adds the code's own
notation tables, which tests/test_ontology.py pins equal to the code's.

The loader refuses a key it does not know, a field that is not one of the
profile's 20 (application/domain.py MANDATORY), an entry with no source, and a
rule or a table row missing any part. `render` gives the text a model's
instructions carry; `render(brief=True)` is the units path's first-pass prompt
input (prompts.py). `render_rules` gives the rules' own text, which no model's
instructions carry; `render_instructions` gives the rules' instructions one model
receives, which the units path's instructions carry (prompts.py,
field_research/prompts, application/production.py). `advice` gives what the file says about one
unit's text: the fields it could belong to and the readings of its notations,
or the open question it holds. `highest_point` gives a country's row of the
table.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, Protocol

import yaml

from ..application.domain import MANDATORY

PATH = Path(__file__).with_name("specimen.yaml")


class OntologyError(ValueError):
    """The file breaks a rule of the loader."""


# What a word in angle brackets stands for in a written form (common.txt:4: a
# word in angle brackets stands for whatever the label writes there). A Roman
# month is written in capitals; the longer numerals come first so that "XII"
# is not read as "X".
PLACEHOLDERS = {
    "n": r"\d+",
    "d": r"\d{1,2}",
    "dd": r"\d{1,2}",
    "d1": r"\d{1,2}",
    "d2": r"\d{1,2}",
    "mm": r"\d{1,2}",
    "a": r"\d{1,2}",
    "b": r"\d{1,2}",
    "yy": r"\d{2}",
    "yyyy": r"\d{4}",
    "Roman month": r"(?:XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)",
    "letter": r"[^\W\d_]",
}
_PIECE = re.compile(r"<([^<>]*)>|( +)|([^<> ]+)")


@dataclass(frozen=True)
class Thing:
    id: str
    name: str
    examples: str
    darwin_core: str
    source: tuple[str, ...]


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    darwin_core: str
    holds: str
    source: tuple[str, ...]
    note: str = ""


@dataclass(frozen=True)
class Route:
    """A kind of unit no notation names, and the fields it could belong to."""

    id: str
    unit: str
    fields: tuple[str, ...]
    means: str
    source: tuple[str, ...]


@dataclass(frozen=True)
class Notation:
    id: str
    written: tuple[str, ...]
    readings: tuple[str, ...]
    fields: tuple[str, ...]
    source: tuple[str, ...]
    note: str = ""
    periods_optional: bool = False
    patterns: tuple[re.Pattern[str], ...] = field(default=(), compare=False, repr=False)


@dataclass(frozen=True)
class Question:
    """A meaning no source settles: about units (`written`, matched in a unit's
    text; the unit then carries no field) or about one notation's entry
    (`notation`, never matched; the entry stands as it is). `status` says why
    it stays open."""

    id: str
    written: tuple[str, ...]
    question: str
    context: str
    status: str
    source: tuple[str, ...]
    notation: str = ""
    periods_optional: bool = False
    patterns: tuple[re.Pattern[str], ...] = field(default=(), compare=False, repr=False)


# How a rule is checked today (the file's `rules` comment).
CHECKS = ("code", "model", "not yet")


@dataclass(frozen=True)
class Rule:
    """A relation or check: `check` is how it is checked today; a rule not yet
    checked names in `when` the work package that builds it. `instruction` is
    what a model does under the rule; the experts of `fields`, and with
    `reading` the readers and the first pass, receive it, and the organiser
    receives every rule's (Ontology.render_instructions). With `derives`,
    field_research/derive.py fills the rule's fields by it, and the rule is
    the one the basis of a value it derives names (derive.DERIVED_RULES)."""

    id: str
    statement: str
    check: str
    darwin_core: str
    source: tuple[str, ...]
    instruction: str = ""
    fields: tuple[str, ...] = ()
    reading: bool = False
    when: str = ""
    note: str = ""
    derives: bool = False


@dataclass(frozen=True)
class NotRule:
    """A statement the spec records as not a rule: no check uses it."""

    id: str
    statement: str
    darwin_core: str
    source: tuple[str, ...]


@dataclass(frozen=True)
class HighestPoint:
    """One row of the highest-point table: a country, its highest point, and
    the point's elevation in metres, by their Wikidata items."""

    country: str
    country_name: str
    point: str
    point_name: str
    elevation_m: Decimal


@dataclass(frozen=True)
class HighestPoints:
    """The highest-point table and the one citation of its rows: the query,
    where and when it ran, and how one row per country was chosen."""

    source: str
    endpoint: str
    retrieved: str
    query: str
    selection: str
    rows: tuple[HighestPoint, ...]


@dataclass(frozen=True)
class Tables:
    """The code's own notation tables, as the file holds them: the unit words
    application/geography_tool.NOTATIONS drops, field_research/written's
    ELEVATION_UNITS, RANGE_WORDS and RANGE_SIGNS, and the names of application/
    date_notations.NOTATIONS' notations (selectors of how a literal is read),
    each with an example it reads first.
    tests/test_ontology.py pins each equal to the code's."""

    place_unit_words: tuple[str, ...]
    elevation_units: Mapping[str, tuple[str, ...]]
    range_words: Mapping[str, tuple[str, ...]]
    range_signs: tuple[str, ...]
    date_notations: tuple[tuple[str, str], ...]


# The models that carry the rules' instructions (Ontology.render_instructions),
# each with the line that heads them.
INSTRUCTED = {
    "reader": "The specimen ontology's rules about reading a label; transcribe the label exactly as written all the same:",
    "first_pass": "The specimen ontology's rules about reading a label:",
    "organiser": "The specimen ontology's rules:",
    "expert": "The specimen ontology's rules for this field:",
}


# The notations that name no field and hold for any collection's labels: the only fieldless
# ones the text of a profile that declares its own fields carries (Ontology.render_profile).
# The others are facts about insect slides (a slide code, a host marker, a sex no insect
# field holds).
GENERAL_NOTATIONS = ("uncertain",)
# A rule whose instruction gives an insect slide's code as its example, as a profile that
# declares its own fields receives it: the rule without the example (render_instructions).
DECLARED_INSTRUCTIONS = {"code_is_no_date": "A code is never a date nor part of one."}


class ProfileField(Protocol):
    """What a profile says of one field it declares (collection_profiles.FieldSpec)."""

    @property
    def key(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def meaning(self) -> str: ...
    @property
    def headings(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class Advice:
    """What the file says about one unit's text."""

    fields: tuple[str, ...] = ()
    means: tuple[str, ...] = ()
    notations: tuple[str, ...] = ()
    questions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Ontology:
    version: str
    frame: Mapping[str, Any]
    things: tuple[Thing, ...]
    fields: tuple[Field, ...]
    routing: tuple[Route, ...]
    notation_rule: str
    notations: tuple[Notation, ...]
    questions: tuple[Question, ...]
    rules: tuple[Rule, ...]
    not_rules: tuple[NotRule, ...]
    highest_points: HighestPoints
    tables: Tables

    def highest_point(self, country: str) -> HighestPoint | None:
        """The table's row for a country's Wikidata item, or None."""
        return next((row for row in self.highest_points.rows if row.country == country), None)

    def render_rules(self) -> str:
        """The rules as one text: each rule's statement, its Darwin Core term
        and how it is checked; then the statements that are not rules. No
        model's instructions carry it: they carry each rule's instruction
        (render_instructions)."""
        how = {"code": "checked by code", "model": "checked by a model", "not yet": "not yet checked"}
        lines = [
            f"Specimen ontology rules, version {self.version}. Each rule names its Darwin Core term "
            "and how it is checked.",
        ]
        lines += [f"- {rule.id}: {_sentence(rule.statement)} (Darwin Core: {rule.darwin_core}; {how[rule.check]}.)"
                  for rule in self.rules]
        lines += ["", "Not rules:"]
        lines += [f"- {entry.id}: {_sentence(entry.statement)} (Darwin Core: {entry.darwin_core}.)"
                  for entry in self.not_rules]
        return "\n".join(lines) + "\n"

    def render_instructions(self, model: str, field: str | None = None, *,
                            keys: Collection[str] | None = None) -> str:
        """The rules' instructions one model receives, under its heading
        (INSTRUCTED), in the file's order: an `expert` those whose `fields` name
        its `field`; a `reader` and the `first_pass` those marked `reading`;
        the `organiser` every rule's. "" when none concerns it.

        `keys` are the field keys of a profile that declares its own fields: its
        expert's `field` is one of them, its reader, first pass and organiser
        receive only a rule that names no field or names one of them, and a rule
        worded with an insect slide's example is given without it
        (DECLARED_INSTRUCTIONS)."""
        if model not in INSTRUCTED:
            raise OntologyError(f"no model {model!r}")
        if (model == "expert") != (field is not None):
            raise OntologyError("an expert's rules need its field, and only an expert's")
        if keys is None:
            if field is not None and field not in MANDATORY:
                raise OntologyError(f"{field!r} is not one of the profile's 20 fields")
            rules = [rule for rule in self.rules if model == "organiser"
                or (model == "expert" and field in rule.fields) or (model in ("reader", "first_pass") and rule.reading)]
        else:
            if field is not None and field not in keys:
                raise OntologyError(f"{field!r} is not one of the profile's fields")
            rules = [rule for rule in self.rules if (field in rule.fields if model == "expert" else (
                (model == "organiser" or rule.reading) and (not rule.fields or any(key in keys for key in rule.fields))))]
        if not rules:
            return ""
        worded = DECLARED_INSTRUCTIONS if keys is not None else {}
        return "\n".join([INSTRUCTED[model],
            *(f"- {_sentence(worded.get(rule.id, rule.instruction))}" for rule in rules)]) + "\n"

    def advice(self, text: str, kind: str | None = None) -> Advice:
        """The fields and readings the file gives a unit's text.

        Every written form of every notation and question is looked for in
        the text; a match inside a longer match is dropped (no part of a
        slide code is a date). A unit that holds an open question carries no
        field and no reading until the owner's reading (spec section 5).
        `kind` names a routing entry, a judgement of the unit no notation
        makes (a place's name): its fields follow the notations'."""
        route = None
        if kind is not None:
            route = next((entry for entry in self.routing if entry.id == kind), None)
            if route is None:
                raise OntologyError(f"no routing entry {kind!r}")
        found = [
            (match.start(), match.end(), entry)
            for entry in (*self.questions, *self.notations)
            for pattern in entry.patterns
            for match in pattern.finditer(text)
            if match.end() > match.start()
        ]
        kept = sorted(
            (item for item in found if not any(
                other[0] <= item[0] and item[1] <= other[1]
                and other[1] - other[0] > item[1] - item[0]
                for other in found)),
            key=lambda item: (item[0], item[1]),
        )
        questions = _unique(entry.id for _, _, entry in kept if isinstance(entry, Question))
        if questions:
            return Advice(questions=questions)
        notations = [entry for _, _, entry in kept if isinstance(entry, Notation)]
        notations = list({entry.id: entry for entry in notations}.values())
        fields = [key for entry in notations for key in entry.fields]
        means = [reading for entry in notations for reading in entry.readings]
        if route is not None:
            fields += route.fields
            means.append(route.means)
        return Advice(
            fields=_unique(fields),
            means=_unique(means),
            notations=tuple(entry.id for entry in notations),
        )

    def render(self, brief: bool = False) -> str:
        """The ontology as a model's instructions carry it.

        `brief` leaves out the things, the fields' descriptions and notes, and the notation
        rule."""
        frame = self.frame
        lines = [
            f"Specimen ontology, version {self.version}. Its frame is the "
            f"{frame['name']} ({frame['reference']}).",
        ]
        if not brief:
            lines += ["", "Things the labels describe (examples on labels; the Darwin Core class and terms):"]
            lines += [f"- {thing.name}: {thing.examples} (in Darwin Core, {thing.darwin_core})." for thing in self.things]
        if brief:
            lines += ["", "The profile's 20 fields (key, display name, Darwin Core term):"]
            lines += [f"- {entry.key} ({entry.label}), {entry.darwin_core}" for entry in self.fields]
        else:
            lines += ["", "The profile's 20 fields (key, display name, Darwin Core term: what it holds):"]
            for entry in self.fields:
                note = f" {_sentence(entry.note)}" if entry.note else ""
                lines.append(f"- {entry.key} ({entry.label}), {entry.darwin_core}: {entry.holds}{note}")
        lines += [
            "",
            "The fields a unit could belong to are advice only: every field's expert receives "
            "every unit. A notation below names its fields. Where no notation does:",
        ]
        lines += [
            f"- {_capital(route.unit)}: {', '.join(route.fields)}. {_capital(_sentence(route.means))}"
            for route in self.routing
        ]
        lines += [
            "",
            "Label notations and every reading each allows. A word in angle brackets stands "
            "for what the label writes there: <n> a number; <d>, <dd>, <d1>, <d2>, <mm>, <a> "
            "and <b> a day's or a month's one or two digits; <yy> a two-digit year; <yyyy> a "
            "four-digit year; <Roman month> a Roman numeral I to XII; <letter> one letter.",
        ]
        if not brief:
            lines.append(self.notation_rule)
        for notation in self.notations:
            written = ", ".join(f'"{form}"' for form in notation.written)
            readings = "; or ".join(notation.readings)
            where = f" [{', '.join(notation.fields)}]" if notation.fields else " [no field]"
            note = f" {_sentence(notation.note)}" if notation.note else ""
            lines.append(f"- {written}: {readings}{where}.{note}")
        lines += ["", "Meanings no source settles yet; a unit holding one carries no field."]
        for question in self.questions:
            if question.written:
                written = ", ".join(f'"{form}"' for form in question.written)
                lines.append(f"- {written}: {question.question}")
        about = [question for question in self.questions if question.notation]
        if about:
            lines.append("Meanings about a notation above that no source settles yet; its entry stands as it is:")
            notations = {notation.id: notation for notation in self.notations}
            for question in about:
                written = ", ".join(f'"{form}"' for form in notations[question.notation].written)
                lines.append(f"- {written}: {question.question}")
        return "\n".join(lines) + "\n"

    def render_profile(self, fields: Sequence[ProfileField]) -> str:
        """The ontology as the instructions of a profile that declares its own fields carry
        it (collection_profiles.CollectionProfile.fields), in place of `render`.

        It holds the profile's own field list (each field's key, label, meaning and the
        headings its labels print for it), then what this file says of those fields alone:
        a routing entry or a notation is kept when it names one of the profile's fields,
        with the others' keys left out, and so is a notation that names no field and holds
        for any label (GENERAL_NOTATIONS). The things, the open questions and the notations
        of insect slides are left out: they describe the insect profile's labels."""
        keys = [entry.key for entry in fields]
        if not keys or len(set(keys)) != len(keys):
            raise OntologyError("a profile's fields are one or more, each key once")
        frame = self.frame
        lines = [
            f"Specimen ontology, version {self.version}. Its frame is the "
            f"{frame['name']} ({frame['reference']}).",
            "",
            f"The profile's {len(keys)} fields (key, display name: what it holds; then the headings "
            "its labels print for it, when any):",
        ]
        for entry in fields:
            printed = ", ".join(f'"{heading}"' for heading in entry.headings)
            headings = f" Printed headings: {printed}." if printed else ""
            lines.append(f"- {entry.key} ({entry.label}): {_sentence(entry.meaning)}{headings}")
        routes = [(route, [key for key in route.fields if key in keys]) for route in self.routing]
        routes = [(route, named) for route, named in routes if named]
        notations = [(notation, [key for key in notation.fields if key in keys]) for notation in self.notations]
        notations = [(notation, named) for notation, named in notations
            if named or notation.id in GENERAL_NOTATIONS]
        advice = "The fields a unit could belong to are advice only: every field's expert receives every unit."
        if notations:
            advice += " A notation below names its fields."
        if routes:
            advice += " Where no notation does:"
        lines += ["", advice]
        lines += [
            f"- {_capital(route.unit)}: {', '.join(named)}. {_capital(_sentence(route.means))}"
            for route, named in routes
        ]
        if notations:
            lines += [
                "",
                "Label notations and every reading each allows. A word in angle brackets stands "
                "for what the label writes there: <n> a number; <d>, <dd>, <d1>, <d2>, <mm>, <a> "
                "and <b> a day's or a month's one or two digits; <yy> a two-digit year; <yyyy> a "
                "four-digit year; <Roman month> a Roman numeral I to XII; <letter> one letter.",
            ]
        for notation, named in notations:
            written = ", ".join(f'"{form}"' for form in notation.written)
            readings = "; or ".join(notation.readings)
            where = f" [{', '.join(named)}]" if named else " [no field]"
            note = f" {_sentence(notation.note)}" if notation.note else ""
            lines.append(f"- {written}: {readings}{where}.{note}")
        return "\n".join(lines) + "\n"


def _unique(values) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _sentence(text: str) -> str:
    return text if text.endswith((".", "?", "!")) else text + "."


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


class _Loader(yaml.SafeLoader):
    """A safe loader that refuses a key written twice in one mapping."""


def _mapping(loader: _Loader, node: yaml.MappingNode, deep: bool = False) -> dict:
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise OntologyError(f"key {key!r} written twice (line {key_node.start_mark.line + 1})")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _entry(value: Any, where: str, required: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise OntologyError(f"{where} must be a mapping")
    unknown = sorted(set(value) - required - optional, key=str)
    if unknown:
        raise OntologyError(f"{where}: unknown key {unknown[0]!r}")
    missing = sorted(required - set(value))
    if "source" in missing:
        raise OntologyError(f"{where} has no source")
    if missing:
        raise OntologyError(f"{where}: missing key {missing[0]!r}")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OntologyError(f"{where} must be a non-empty string")
    return value.strip()


def _texts(value: Any, where: str, *, empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not empty):
        raise OntologyError(f"{where} must be a {'' if empty else 'non-empty '}list")
    return tuple(_text(item, f"{where}[{index}]") for index, item in enumerate(value))


def _source(value: dict, where: str) -> tuple[str, ...]:
    """The entry's sources: a non-empty list, no item empty."""
    sources = value.get("source")
    if (not isinstance(sources, list) or not sources
            or any(not isinstance(item, str) or not item.strip() for item in sources)):
        raise OntologyError(f"{where} has no source")
    return tuple(item.strip() for item in sources)


def _fields(value: Any, where: str) -> tuple[str, ...]:
    keys = _texts(value, where, empty=True)
    for key in keys:
        if key not in MANDATORY:
            raise OntologyError(f"{where}: {key!r} is not one of the profile's 20 fields")
    if len(set(keys)) != len(keys):
        raise OntologyError(f"{where} names a field twice")
    return keys


def _flag(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise OntologyError(f"{where} must be true or false")
    return value


def _patterns(forms: tuple[str, ...], periods_optional: bool, where: str) -> tuple[re.Pattern[str], ...]:
    """Each written form as a pattern (the file's header states the rules)."""
    patterns = []
    for form in forms:
        pieces = list(_PIECE.finditer(form))
        if "".join(piece.group(0) for piece in pieces) != form:
            raise OntologyError(f"{where}: {form!r} has an angle bracket that opens no placeholder")
        parts = []
        for index, piece in enumerate(pieces):
            name, space, literal = piece.groups()
            if name is not None:
                if name not in PLACEHOLDERS:
                    raise OntologyError(f"{where}: {form!r} uses the unknown placeholder <{name}>")
                parts.append(PLACEHOLDERS[name])
            elif space is not None:
                parts.append(r"\s*")
            elif periods_optional and index == len(pieces) - 1 and literal.endswith("."):
                parts.append(f"(?i:{re.escape(literal[:-1])})" if literal[:-1] else "")
                parts.append(r"(?:\.|(?!\w))")
            else:
                parts.append(f"(?i:{re.escape(literal)})")
        first, last = form[0], form[-1]
        begins_in_a_word = pieces[0].group(1) is not None or first.isalnum()
        ends_in_a_word = pieces[-1].group(1) is not None or last.isalnum()
        before = r"(?<!\w)" if begins_in_a_word else ""
        after = r"(?!\w)" if ends_in_a_word else ""
        patterns.append(re.compile(before + "".join(parts) + after))
    return tuple(patterns)


def _unique_ids(entries, where: str) -> None:
    ids = [entry.id for entry in entries]
    if len(set(ids)) != len(ids):
        raise OntologyError(f"{where}: an id is written twice")


TOP = {"version", "frame", "things", "fields", "routing", "notation_rule", "notations", "questions", "rules",
       "not_rules", "highest_points", "tables"}
QID = re.compile(r"Q[1-9]\d*")


def parse(data: Any) -> Ontology:
    """The ontology from the file's parsed contents; refused when it breaks a rule."""
    top = _entry(data, "the file", TOP)
    frame = _entry(top["frame"], "frame", {"name", "reference", "source"})
    _text(frame["name"], "frame.name")
    _text(frame["reference"], "frame.reference")
    _source(frame, "frame")

    things = []
    for index, value in enumerate(_list(top["things"], "things")):
        where = f"things[{index}]"
        entry = _entry(value, where, {"id", "name", "examples", "darwin_core", "source"})
        things.append(Thing(
            id=_text(entry["id"], f"{where}.id"),
            name=_text(entry["name"], f"{where}.name"),
            examples=_text(entry["examples"], f"{where}.examples"),
            darwin_core=_text(entry["darwin_core"], f"{where}.darwin_core"),
            source=_source(entry, where),
        ))
    _unique_ids(things, "things")

    fields = []
    for index, value in enumerate(_list(top["fields"], "fields")):
        where = f"fields[{index}]"
        entry = _entry(value, where, {"key", "label", "darwin_core", "holds", "source"}, frozenset({"note"}))
        key = _text(entry["key"], f"{where}.key")
        if key not in MANDATORY:
            raise OntologyError(f"{where}: {key!r} is not one of the profile's 20 fields")
        fields.append(Field(
            key=key,
            label=_text(entry["label"], f"{where}.label"),
            darwin_core=_text(entry["darwin_core"], f"{where}.darwin_core"),
            holds=_text(entry["holds"], f"{where}.holds"),
            source=_source(entry, where),
            note=_text(entry["note"], f"{where}.note") if "note" in entry else "",
        ))
    keys = [entry.key for entry in fields]
    if sorted(keys) != sorted(MANDATORY):
        missing = [key for key in MANDATORY if key not in keys]
        raise OntologyError(f"fields must list each of the profile's 20 fields once; missing {missing}")

    routing = []
    for index, value in enumerate(_list(top["routing"], "routing")):
        where = f"routing[{index}]"
        entry = _entry(value, where, {"id", "unit", "fields", "means", "source"})
        routing.append(Route(
            id=_text(entry["id"], f"{where}.id"),
            unit=_text(entry["unit"], f"{where}.unit"),
            fields=_fields(entry["fields"], f"{where}.fields"),
            means=_text(entry["means"], f"{where}.means"),
            source=_source(entry, where),
        ))
    _unique_ids(routing, "routing")

    rule = _entry(top["notation_rule"], "notation_rule", {"text", "source"})
    _source(rule, "notation_rule")

    notations = []
    for index, value in enumerate(_list(top["notations"], "notations")):
        where = f"notations[{index}]"
        entry = _entry(value, where, {"id", "written", "readings", "fields", "source"},
                       frozenset({"note", "periods_optional"}))
        written = _texts(entry["written"], f"{where}.written")
        optional = _flag(entry.get("periods_optional", False), f"{where}.periods_optional")
        notations.append(Notation(
            id=_text(entry["id"], f"{where}.id"),
            written=written,
            readings=_texts(entry["readings"], f"{where}.readings"),
            fields=_fields(entry["fields"], f"{where}.fields"),
            source=_source(entry, where),
            note=_text(entry["note"], f"{where}.note") if "note" in entry else "",
            periods_optional=optional,
            patterns=_patterns(written, optional, where),
        ))
    _unique_ids(notations, "notations")

    questions = []
    for index, value in enumerate(_list(top["questions"], "questions")):
        where = f"questions[{index}]"
        entry = _entry(value, where, {"id", "question", "context", "status", "source"},
                       frozenset({"written", "notation", "periods_optional"}))
        if ("written" in entry) == ("notation" in entry):
            raise OntologyError(f"{where} needs written forms or a notation, not both")
        written = _texts(entry["written"], f"{where}.written") if "written" in entry else ()
        notation = _text(entry["notation"], f"{where}.notation") if "notation" in entry else ""
        if notation and notation not in {item.id for item in notations}:
            raise OntologyError(f"{where}: no notation {notation!r}")
        optional = _flag(entry.get("periods_optional", False), f"{where}.periods_optional")
        questions.append(Question(
            id=_text(entry["id"], f"{where}.id"),
            written=written,
            notation=notation,
            question=_text(entry["question"], f"{where}.question"),
            context=_text(entry["context"], f"{where}.context"),
            status=_text(entry["status"], f"{where}.status"),
            source=_source(entry, where),
            periods_optional=optional,
            patterns=_patterns(written, optional, where),
        ))
    _unique_ids(questions, "questions")

    rules = []
    for index, value in enumerate(_list(top["rules"], "rules")):
        where = f"rules[{index}]"
        entry = _entry(value, where, {"id", "statement", "instruction", "fields", "check", "darwin_core", "source"},
                       frozenset({"reading", "when", "note", "derives"}))
        check = _text(entry["check"], f"{where}.check")
        if check not in CHECKS:
            raise OntologyError(f"{where}.check must be one of {', '.join(CHECKS)}, not {check!r}")
        if (check == "not yet") != ("when" in entry):
            raise OntologyError(f"{where}: a rule names `when` if and only if it is not yet checked")
        rules.append(Rule(
            id=_text(entry["id"], f"{where}.id"),
            statement=_text(entry["statement"], f"{where}.statement"),
            check=check,
            darwin_core=_text(entry["darwin_core"], f"{where}.darwin_core"),
            source=_source(entry, where),
            instruction=_text(entry["instruction"], f"{where}.instruction"),
            fields=_fields(entry["fields"], f"{where}.fields"),
            reading=_flag(entry.get("reading", False), f"{where}.reading"),
            when=_text(entry["when"], f"{where}.when") if "when" in entry else "",
            note=_text(entry["note"], f"{where}.note") if "note" in entry else "",
            derives=_flag(entry.get("derives", False), f"{where}.derives"),
        ))
    derived = [key for rule in rules if rule.derives for key in rule.fields]
    if len(derived) != len(set(derived)):
        raise OntologyError("rules: a field is derived by two rules")
    not_rules = []
    for index, value in enumerate(_list(top["not_rules"], "not_rules")):
        where = f"not_rules[{index}]"
        entry = _entry(value, where, {"id", "statement", "darwin_core", "source"})
        not_rules.append(NotRule(
            id=_text(entry["id"], f"{where}.id"),
            statement=_text(entry["statement"], f"{where}.statement"),
            darwin_core=_text(entry["darwin_core"], f"{where}.darwin_core"),
            source=_source(entry, where),
        ))
    _unique_ids([*rules, *not_rules], "rules and not_rules")

    return Ontology(
        version=_text(top["version"], "version"),
        frame=dict(frame),
        things=tuple(things),
        fields=tuple(fields),
        routing=tuple(routing),
        notation_rule=_text(rule["text"], "notation_rule.text"),
        notations=tuple(notations),
        questions=tuple(questions),
        rules=tuple(rules),
        not_rules=tuple(not_rules),
        highest_points=_highest_points(top["highest_points"]),
        tables=_tables(top["tables"]),
    )


def _tables(value: Any) -> Tables:
    """The code's notation tables, refused when a table or its source is
    missing, a list is empty or holds an empty item, or a key is unknown."""
    tables = _entry(value, "tables", {"place_unit_words", "elevation_units", "range_joiners", "date_notations"})
    words = _entry(tables["place_unit_words"], "tables.place_unit_words", {"means", "words", "source"})
    units = _entry(tables["elevation_units"], "tables.elevation_units", {"means", "units", "source"})
    joiners = _entry(tables["range_joiners"], "tables.range_joiners", {"means", "words", "signs", "source"})
    dates = _entry(tables["date_notations"], "tables.date_notations", {"means", "notations", "source"})
    for name, table in (("place_unit_words", words), ("elevation_units", units), ("range_joiners", joiners),
            ("date_notations", dates)):
        _text(table["means"], f"tables.{name}.means")
        _source(table, f"tables.{name}")
    for name in ("units", "words"):
        found = (units if name == "units" else joiners)[name]
        if not isinstance(found, dict) or not found:
            raise OntologyError(f"tables: {name} must be a non-empty mapping")
    notations = []
    for index, item in enumerate(_list(dates["notations"], "tables.date_notations.notations")):
        where = f"tables.date_notations.notations[{index}]"
        entry = _entry(item, where, {"order", "example"})
        notations.append((_text(entry["order"], f"{where}.order"), _text(entry["example"], f"{where}.example")))
    return Tables(
        place_unit_words=_texts(words["words"], "tables.place_unit_words.words"),
        elevation_units={unit: _texts(spelled, f"tables.elevation_units.units.{unit}")
            for unit, spelled in units["units"].items()},
        range_words={language: _texts(spelled, f"tables.range_joiners.words.{language}")
            for language, spelled in joiners["words"].items()},
        range_signs=_texts(joiners["signs"], "tables.range_joiners.signs"),
        date_notations=tuple(notations),
    )


def _highest_points(value: Any) -> HighestPoints:
    """The table, refused when its citation or a row misses a part, a Q-id is
    malformed, an elevation is not a positive number, or a country is written
    twice."""
    table = _entry(value, "highest_points", {"source", "endpoint", "retrieved", "query", "selection", "rows"})
    rows = []
    for index, row in enumerate(_list(table["rows"], "highest_points.rows")):
        where = f"highest_points.rows[{index}]"
        _entry(row, where, {"country", "country_name", "point", "point_name", "elevation_m"})
        for key in ("country", "point"):
            if not isinstance(row[key], str) or not QID.fullmatch(row[key]):
                raise OntologyError(f"{where}.{key} must be a Wikidata Q-id")
        elevation = row["elevation_m"]
        if isinstance(elevation, bool) or not isinstance(elevation, (int, float)) or not elevation > 0:
            raise OntologyError(f"{where}.elevation_m must be a positive number")
        rows.append(HighestPoint(
            country=row["country"],
            country_name=_text(row["country_name"], f"{where}.country_name"),
            point=row["point"],
            point_name=_text(row["point_name"], f"{where}.point_name"),
            elevation_m=Decimal(str(elevation)),
        ))
    countries = [row.country for row in rows]
    if len(set(countries)) != len(countries):
        raise OntologyError("highest_points.rows: a country is written twice")
    return HighestPoints(
        source=_text(table["source"], "highest_points.source"),
        endpoint=_text(table["endpoint"], "highest_points.endpoint"),
        retrieved=_text(table["retrieved"], "highest_points.retrieved"),
        query=_text(table["query"], "highest_points.query"),
        selection=_text(table["selection"], "highest_points.selection"),
        rows=tuple(rows),
    )


def _list(value: Any, where: str) -> list:
    if not isinstance(value, list) or not value:
        raise OntologyError(f"{where} must be a non-empty list")
    return value


def read(text: str) -> Ontology:
    """The ontology from the file's text."""
    try:
        data = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as error:
        raise OntologyError(f"the file is not valid YAML: {error}") from error
    return parse(data)


@cache
def ontology() -> Ontology:
    """The ontology of the file this package ships."""
    return read(PATH.read_text(encoding="utf-8"))


def render(brief: bool = False) -> str:
    """The shipped ontology as a model's instructions carry it (`brief`: the first pass's)."""
    return ontology().render(brief)


def render_rules() -> str:
    """The shipped ontology's rules as one text (Ontology.render_rules)."""
    return ontology().render_rules()


def render_instructions(model: str, field: str | None = None, *, keys: Collection[str] | None = None) -> str:
    """The shipped ontology's rules' instructions one model receives
    (Ontology.render_instructions)."""
    return ontology().render_instructions(model, field, keys=keys)


def render_profile(fields: Sequence[ProfileField]) -> str:
    """The shipped ontology as the instructions of a profile that declares its own fields
    carry it (Ontology.render_profile)."""
    return ontology().render_profile(fields)
