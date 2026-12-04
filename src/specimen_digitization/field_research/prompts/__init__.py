"""Each field expert's instructions: the shared rules, then the field's own brief.

The files ship inside the package (hatch includes every file under
src/specimen_digitization), like research_harness/prompts. The shared rules'
range and elevation-unit lines are rendered from field_research.written, the
tables the range and unit rules read, so they cannot drift.
"""

from __future__ import annotations

import hashlib
from functools import cache
from pathlib import Path

from specimen_digitization.application.collection_profiles import (
    CatalogueNumberRule,
    CollectionProfile,
    FieldSpec,
)

from ..contracts import FIELD_TOOLS
from ..written import RANGE_MARKER, UNIT_MARKER, range_line, unit_line

# The display names of PRD's mandatory-field table.
FIELD_LABELS = {
    "fmnh_ins_number": "FMNH-INS#",
    "collection_code": "Collection Code",
    "country": "Country",
    "province_state": "Province/State",
    "county": "County",
    "city": "City",
    "precise_location": "Precise Location",
    "elevation_from_m": "Elevation From (m)",
    "elevation_to_m": "Elevation To (m)",
    "elevation_from_ft": "Elevation From (ft)",
    "elevation_to_ft": "Elevation To (ft)",
    "habitat": "Habitat",
    "collection_method": "Collection Method",
    "date_visited_from": "Date Visited From",
    "date_visited_to": "Date Visited To",
    "collectors": "Collectors",
    "verbatim_dts": "Verbatim D/T/S",
    "taxon": "Taxon",
    "identified_by_irn": "Identified by IRN",
    "date_identified": "Date Identified",
}

_ROOT = Path(__file__).parent


def _read(name: str) -> str:
    """A file of this folder, stripped."""
    return (_ROOT / name).read_text(encoding="utf-8").strip()


@cache
def _insect_instructions(key: str) -> str:
    """The expert's whole instructions for one field; an unknown field is refused: the shared
    rules, then the specimen ontology's brief text (ontology.render(brief=True), as the first
    pass carries it), then the instructions of the ontology's rules that name this field
    (ontology.render_instructions("expert", key)), when any does, then the field's brief.
    Every request an expert sends carries its instructions, which budget.input_token_bound
    counts against budget.DEFAULT_MAX_INPUT_TOKENS."""
    if key not in FIELD_TOOLS or key not in FIELD_LABELS:
        raise KeyError(f"no field brief for {key!r}")
    common = _read("common.txt")
    for marker, line in ((RANGE_MARKER, range_line()), (UNIT_MARKER, unit_line())):
        if common.count(marker) != 1:
            raise ValueError(f"common.txt must hold the marker {marker!r} once")
        common = common.replace(marker, line)
    brief = _read(f"{key}.txt")
    from specimen_digitization.ontology import render, render_instructions

    common += "\n\n" + render(brief=True).strip()
    if rules := render_instructions("expert", key).strip():
        common += "\n\n" + rules
    return common + "\n\n" + brief + "\n"


# The whole source is pinned so a new collection-specific sentence cannot pass unnoticed.
_COMMON_DIGEST = "sha256:1b7df84646bbef8088607b7ff59bd11e3bc1f1ae6816043b787f346eef00fbf3"
_COMMON_REPLACEMENTS = (
    ('museum insect specimen', '{specimen_term}'),
    ('<Genus>', '<Word>'),
    ('When your brief\'s value is part of a candidate (the number in "ca. <n> m"),', "When your brief's value is part of a candidate,"),
    (' A date or an elevation is never one end of a range, however the range is joined (see Label notations: "<Roman month>-<d2>-<yy>" of "<Roman month>-<d1>-<yy> to <Roman month>-<d2>-<yy>" or "<Roman month>-<d1>-<yy> au <Roman month>-<d2>-<yy>", "<n2> m" of "<n1> bis <n2> m" or "<n1> m - <n2> m", "<Month> <yyyy>" of "<d1>-<d2> <Month> <yyyy>"): copy the whole range. A place or a collection code never holds an elevation, a date or a range of them ("<Town>, <n>ft.", "<Roman month>-<dd>-<yy>" as a code): copy its own text and leave the other out.', ' Copy the whole text for your field, never text that belongs to another field.'),
    ("Never take text that is another field's value or candidate, such as an elevation or a date inside a locality:", "Never take text that is another field's value or candidate:"),
    ('a town for labels that name only a province or a mountain, an identification date for labels whose only date is the collecting date.', 'a value for which the labels write only another field.'),
    ('- ELEVATION_UNITS', ''),
)


def _declared_common(profile: CollectionProfile) -> str:
    common = _read("common.txt")
    if "sha256:" + hashlib.sha256(common.encode()).hexdigest() != _COMMON_DIGEST:
        raise ValueError("common.txt changed: review the declared profile's shared rules")
    for old, new in _COMMON_REPLACEMENTS:
        if common.count(old) != 1:
            raise ValueError(f"common.txt must hold {old!r} once")
        common = common.replace(old, new)
    common = common.replace("{specimen_term}", profile.specimen_term)
    common = common.replace(RANGE_MARKER, range_line())
    if not any(s.key in {"date_visited_from", "date_visited_to"} for s in profile.fields):
        common = "\n".join(line for line in common.splitlines() if not line.startswith("- parse_date"))
    return common + f"\n\nCollection: {profile.collection_name}."


def catalogue_form(rule: CatalogueNumberRule) -> str:
    """The form the profile's catalogue-number rule accepts, for the brief and tool."""
    series = ", ".join(rule.prefixes)
    after = "may also follow the digits" if rule.prefix_after else "must precede the digits"
    bare = "count as a catalogue number" if rule.bare else "do not count as a catalogue number"
    prefix = f"Series prefixes: {series}; series letters {after}. " if series else "No series prefix is used. "
    return (prefix +
        f"The number has {rule.min_digits} to {rule.max_digits} digits. "
        f"Bare digits {bare}. An optional FMNH may precede the number. "
        "Series letters may be in either case, with a full stop after each letter. "
        "Leading zeros are part of the number: never drop, add or change a digit.")


def _identifier_brief(spec: FieldSpec, rule: CatalogueNumberRule) -> str:
    return (f"Field: {spec.label} ({spec.key}). The collection's catalogue number.\n\n"
        + catalogue_form(rule) + "\n"
        "- Call check_catalog_number with the literal exactly as a reading writes it, with its series "
        "and FMNH when written. Answer only a literal the check accepts (status success), "
        "with value set to the catalog_number it returned.\n"
        '- A label saying "uncatalogued" or "not cataloged", or carrying no number of this form, '
        "has no catalogue number: answer label_lacks_value. Never invent one, and never answer "
        "a field number, a locality number, a count or a date as the catalogue number.\n"
        "- The catalogue number is the number alone: its series letters and digits, without the "
        "heading printed before it and without the museum's name around it.\n"
        "- Two different accepted numbers on the specimen's labels are several_possibilities, "
        "with each number as an option and which label writes which; never choose one of them. "
        "One number written with and without a space (the check returns the same catalog_number "
        "for both) is one number: resolve with one reading's literal.\n"
        "- When the check refuses every literal the readings print, no catalogue number settles.")


def _text_brief(spec: FieldSpec) -> str:
    if spec.sources:
        from ..declared_sources import TABLE

        plain = _text_brief(spec.model_copy(update={"sources": ()}))
        plain = plain.replace("Leave value and authority_id empty: the literal is the value.",
                              "Leave value empty: the literal is the value.")
        sources = []
        for source in spec.sources:
            if source == "gbif":
                # The insect taxon brief's own query rule, found by its opening words.
                [query] = [line for line in _read("taxon.txt").splitlines()
                    if line.startswith("- Query with the whole scientific name")]
                sources.append('gbif (GBIF): confirms a scientific name, rank and classification; decides.\n' + query)
            else:
                row = TABLE[source]
                sources.append(f'{source} ({row.name}): confirms "{row.confirms}"; {row.role}. '
                               f"Query: {row.query_form}.")
        return (plain + "\n\nThis field's lookup sources:\n" + "\n".join(sources) +
            "\n- Sources never fill, change or settle this text: reader agreement must settle it on its own. "
            "A no match, ambiguous answer or unavailable source leaves that rule unchanged.\n"
            "- You may attach authority_id only from an answer this record received from a source this field names "
            "whose role is decides. Cite its evidence_id in source_evidence_ids. It must have status success and "
            "exactly one candidate, with detail not starting FALLBACK, whose authority_id you copy. "
            "The query must ask the name the literal writes (for geolex and time_scale, the whole literal, "
            "ignoring case, surrounding whitespace and edge punctuation). The candidate name must equal the query, "
            "ignoring case and spacing. A cleared synonym with another name is support only: keep the label's "
            "own name and leave authority_id empty. An authority failing any of these rules is refused. "
            "Leave value empty in every case.")
    printed = ", ".join(f'"{heading}"' for heading in spec.headings)
    headings = (f"These labels print it under the headings {printed}; it may also stand under no heading."
        if printed else "These labels print no heading for it.")
    meaning = spec.meaning if spec.meaning.endswith((".", "?", "!")) else spec.meaning + "."
    return (f"Field: {spec.label} ({spec.key}). {meaning}\n\n"
        f"{headings}\n"
        "No source changes its text: this field settles from the readings alone.\n"
        "- Answer the label's own wording for it, copied exactly from one reading: never expand, "
        "translate, correct, normalise or complete it from what you know. Leave value and authority_id "
        "empty: the literal is the value. Never take it from another field's text.\n"
        "- Where two labels or two readers write different texts for it, answer several_possibilities "
        "with each text as an option and say which label writes which.\n"
        "- When no reading writes it, answer label_lacks_value: it is not on the label.")


def instructions(key: str, profile: CollectionProfile | None = None) -> str:
    """The cached insect instructions, or instructions from a declared profile's pinned fields.

    Declared instructions are not cached: two snapshots with the same id and version may
    carry different field definitions, so neither may reuse the other's brief.
    """
    if profile is None or not profile.declares_fields:
        return _insect_instructions(key)
    spec = profile.field_spec(key)
    if spec is None:
        raise KeyError(f"no field brief for {key!r}")
    from specimen_digitization.ontology import render_instructions, render_profile

    keys = tuple(s.key for s in profile.fields)
    common = _declared_common(profile) + "\n\n" + render_profile(profile.fields).strip()
    if rules := render_instructions("expert", key, keys=keys).strip():
        common += "\n\n" + rules
    if spec.kind == "shared":
        name = f"declared_{key}.txt" if key in {
            "precise_location", "date_visited_from", "date_visited_to", "collectors"
        } else f"{key}.txt"
        brief = _read(name)
    elif spec.kind == "identifier":
        if profile.catalogue_number is None or profile.catalogue_number.field != key:
            raise ValueError(f"no catalogue-number rule for {key!r}")
        brief = _identifier_brief(spec, profile.catalogue_number)
    elif spec.kind == "text":
        brief = _text_brief(spec)
    else:
        raise ValueError(f"no brief for field kind {spec.kind!r}")
    return common + "\n\n" + brief + "\n"
