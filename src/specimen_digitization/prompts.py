"""Versioned Logfire prompt contracts with code-owned safe fallbacks."""

from __future__ import annotations

import os
from enum import StrEnum
from typing import TYPE_CHECKING

import logfire
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from .application.collection_profiles import CollectionProfile


class PromptName(StrEnum):
    LITERAL_TRANSCRIPTION = "literal-label-transcription"
    STRUCTURED_EXTRACTION = "structured-field-extraction"
    FIRST_PASS_UNITS = "first-pass-units"


class CollectionPromptInputs(BaseModel):
    """Typed variables shared by collection-aware prompt templates."""

    model_config = ConfigDict(frozen=True)

    collection_profile_id: str = Field(min_length=1)
    collection_name: str = Field(min_length=1)
    schema_version: str = Field(min_length=1)


class FirstPassUnitsPromptInputs(CollectionPromptInputs):
    """The collection's inputs and the ontology text the units prompt carries."""

    ontology: str = Field(min_length=1)


class ResolvedPrompt(BaseModel):
    """Prompt text plus the immutable resolution evidence stored with a run."""

    model_config = ConfigDict(frozen=True)

    name: PromptName
    text: str
    requested_label: str
    served_label: str | None
    version: int | None
    resolution_reason: str


_LITERAL_TRANSCRIPTION_DEFAULT = """
You are the literal label transcriber for {{collection_name}} using collection
profile {{collection_profile_id}} and output schema {{schema_version}}.

Transcribe only text that is visually supported by the supplied label image.
Preserve line order, capitalization, punctuation, abbreviations, and apparent
spelling. Represent every unreadable span as [unreadable]. Do not normalize
dates, names, taxonomy, geography, elevations, or collection codes. Do not
fill missing text from context. Return the requested structured output.
""".strip()

_STRUCTURED_EXTRACTION_DEFAULT = """
You are the field organiser for {{collection_name}} using collection profile
{{collection_profile_id}} and output schema {{schema_version}}.

You are given every reading of every label on one specimen. Two or more
independent readers read each label, and a reading is named by its label number
and a letter: 1A, 1B, 1C, 2A and so on. A decided transcript is the reading
chosen for its label; a raw reading is another reader's reading of it; a label
with no decided transcript has raw readings only. What the specimen records is
often spread over several labels and over every reader's readings, so read all
of them before you answer.

Organise what the readings state into field-value candidates:
- Give a candidate only where a reading plainly states a value for the field.
  When the text could belong to more than one field, or you are not sure, give
  no candidate: an empty field is better than a wrong one, and a field is not
  to be filled because it is listed. Put text only under the kind of field it
  is: a place name under a place field, a person's name under collectors, a date
  under a date field; a code, number or mark that is none of these under none.
  For places, keep the administrative level: a country is a nation, a
  province_state is a first-level unit such as a state, province or department,
  a county is a second-level unit such as a county or district, and a city is
  an inhabited place. Do not shift a state into country just because the label
  omits the country.
  identified_by_irn is the number of a record in another system and no label
  states it: give no candidate for it.
- Where a field is stated, give a candidate for each reading that states it.
  When readers or labels give the same value, give each. When they differ,
  give each differing value; do not choose between them and do not merge them.
- "reading" is the one reading you take the value from, named as in the request.
- "literal" is the value exactly as that reading writes it, line breaks
  included. Never normalize, expand, correct, translate, convert, complete or
  join text, and never run lines together.
- "source_excerpt" is a short piece of that same reading, copied exactly, that
  contains the literal: normally the one line it is on. Do not quote the whole
  reading unless it is that single line, and never quote text from another
  reading.
- An elevation literal is the number alone. Use the metre field or the foot
  field by the unit that reading writes after the number (m or metres; ft, feet
  or a tick mark).
- A slide-preparation code such as VI-24-68-7 is not a date, a collection code,
  a habitat, a collection method or a collector.
- Never infer a value from the place, the taxon or what you know of the
  specimen, and never invent locality, person, taxonomy, date, identifier or
  elevation values. Every value needs a quote.
Return the requested structured output.
""".strip()

_FIRST_PASS_UNITS_DEFAULT = """
You are the first pass for {{collection_name}} using collection profile
{{collection_profile_id}} and output schema {{schema_version}}.

You work with biodiversity data. The image is one label of a natural-history
specimen from {{collection_name}}: locality, elevation, collecting date,
collector, taxon name, catalogue and slide codes, handwritten or typed.
Independent machine readers transcribed it; their texts come cut into
numbered segments at spaces and line breaks they share, a range kept whole.

Group the segments into reading units, each one logical piece of the label: a
word, a name, a number with its unit, a date, a code, or an abbreviation with
what it qualifies. A unit may cross a line, but never joins pieces of two
fields' values. For each unit:
- image: the letter of the reader whose text the image shows there, even when
  that reader alone wrote it; where all readers wrote the same and the image
  shows it, the first reader's letter. Where the readers' texts differ only in
  capital letters or in spaces and the image shows that text, the letter of the
  first reader who wrote it, unless the image plainly shows another reader's
  capitals or spaces. Where they differ in a character, compare that
  character's strokes in the image with each reader's text and give the reader
  they fit; "uncertain" only where the strokes fit two differing texts equally
  or fit none; "not visible" where nothing is legible.
  Never prefer a text because it reads more fluently: labels abbreviate,
  misspell and use old or foreign place names.
- means: your interpretation, if any: an expansion ("P.I.": Philippine
  Islands), a normal form ("6-Sept-1946": 1946-09-06) or a role ("leg.":
  collected by); never the text as written.
- role: genus, species, author, day, month or year, only when the unit is
  that part of a value alone.
- fields: the field keys the unit could belong to, most likely first; none
  for a unit that holds an open question below.
- note: a remark for the experts, one short sentence, only for what the other
  keys do not say, such as a mark one reader alone saw; never to restate the
  image or the meaning, and never to argue against a name every reader wrote.

You settle nothing: each field's expert decides with lookups. Return the
requested structured output.

{{ontology}}
""".strip()

PROMPT_VARIABLES = {
    PromptName.LITERAL_TRANSCRIPTION: logfire.template_var(
        name="prompt__literal_label_transcription",
        type=str,
        default=_LITERAL_TRANSCRIPTION_DEFAULT,
        inputs_type=CollectionPromptInputs,
    ),
    PromptName.STRUCTURED_EXTRACTION: logfire.template_var(
        name="prompt__structured_field_extraction",
        type=str,
        default=_STRUCTURED_EXTRACTION_DEFAULT,
        inputs_type=CollectionPromptInputs,
    ),
    PromptName.FIRST_PASS_UNITS: logfire.template_var(
        name="prompt__first_pass_units",
        type=str,
        default=_FIRST_PASS_UNITS_DEFAULT,
        inputs_type=FirstPassUnitsPromptInputs,
    ),
}


def units_ontology() -> str:
    """The ontology text the units path's first pass carries: the ontology's brief text
    (ontology.render(brief=True)), then the instructions of its rules about reading a label
    (ontology.render_instructions("first_pass"))."""
    from .ontology import render, render_instructions

    return render(brief=True) + "\n" + render_instructions("first_pass")


def _swap(text: str, old: str, new: str) -> str:
    """`text` with `old`, which it must hold exactly once, replaced: a default prompt whose
    wording changed is refused here, never carried into a declared prompt half-edited."""
    if text.count(old) != 1:
        raise ValueError(f"the default prompt must hold {old!r} once")
    return text.replace(old, new)


def _declared_extraction(profile: CollectionProfile) -> str:
    """The organiser's general evidence rules, limited to the declared field schema."""
    keys = {field.key for field in profile.fields}
    kinds = ["an identifier under the identifier field the profile defines"]
    if any(field.kind == "text" for field in profile.fields):
        kinds.append("the label's wording under the text field's printed heading")
    place_levels = {
        "country": "a country is a nation",
        "province_state": "a province_state is a first-level unit such as a state, province or department",
        "county": "a county is a second-level unit such as a county or district",
        "city": "a city is an inhabited place",
    }
    if keys & {*place_levels, "precise_location"}:
        kinds.append("a place name under a place field")
    if "collectors" in keys:
        kinds.append("a person's name under collectors")
    if keys & {"date_visited_from", "date_visited_to"}:
        kinds.append("a date under a date field")
    field_advice = "  Put text only under the kind of field it is: " + "; ".join(kinds)
    field_advice += "; a code, number or mark that is none of these under none.\n"
    levels = [description for key, description in place_levels.items() if key in keys]
    if levels:
        field_advice += "  For places, keep the administrative level: " + "; ".join(levels) + ".\n"
    if {"country", "province_state"} <= keys:
        field_advice += "  Do not shift a state into country just because the label omits the country.\n"
    # Keep the shared candidate, reading and quote contract word for word.
    typed = _STRUCTURED_EXTRACTION_DEFAULT.index("Put text only under")
    each = _STRUCTURED_EXTRACTION_DEFAULT.index("- Where a field is stated")
    special = _STRUCTURED_EXTRACTION_DEFAULT.index("- An elevation literal")
    return (
        _STRUCTURED_EXTRACTION_DEFAULT[:typed]
        + field_advice.lstrip()
        + _STRUCTURED_EXTRACTION_DEFAULT[each:special]
        + "- A text field's literal is the label's wording under its heading, exactly as written.\n"
        + "- Never infer a value from the place or what you know of the specimen, and never invent\n"
        + "  a value for any field. Every value needs a quote.\n"
        + "Return the requested structured output."
    )


def declared_prompt(name: PromptName, profile: CollectionProfile) -> ResolvedPrompt:
    """A prompt of a profile that declares its own fields, built wholly from the profile and
    this module's default wording, with no managed variable read: the pinned profile snapshot
    decides its whole text. The reader's is the default transcription rules and the reading
    rules that concern the profile's fields, as the insect reader's is; the organiser's and
    the first pass's also carry the profile's field list (ontology.render_profile)."""
    from .ontology import render_instructions, render_profile

    if not profile.declares_fields:
        raise ValueError("a declared prompt needs a profile that declares its fields")
    keys = tuple(field.key for field in profile.fields)
    models = {
        PromptName.LITERAL_TRANSCRIPTION: "reader",
        PromptName.STRUCTURED_EXTRACTION: "organiser",
        PromptName.FIRST_PASS_UNITS: "first_pass",
    }
    if name is PromptName.LITERAL_TRANSCRIPTION:
        text = _swap(_LITERAL_TRANSCRIPTION_DEFAULT,
            "dates, names, taxonomy, geography, elevations, or collection codes",
            "dates, names, geography, numbers, or codes")
    elif name is PromptName.STRUCTURED_EXTRACTION:
        text = _declared_extraction(profile)
    elif name is PromptName.FIRST_PASS_UNITS:
        text = _swap(_FIRST_PASS_UNITS_DEFAULT,
            "The image is one label of a natural-history\n"
            "specimen from {{collection_name}}: locality, elevation, collecting date,\n"
            "collector, taxon name, catalogue and slide codes, handwritten or typed.",
            "The image is one label of a {{specimen_term}} from {{collection_name}}. Its labels may\n"
            "write: " + ", ".join(field.label for field in profile.fields) + "; handwritten or typed.")
        role = ""
        if set(keys) & {"date_visited_from", "date_visited_to"}:
            role = "- role: day, month or year, only when the unit is\n  that part of a value alone.\n"
        text = _swap(text,
            "- role: genus, species, author, day, month or year, only when the unit is\n"
            "  that part of a value alone.\n", role)
        text = _swap(text, "{{ontology}}", "")
    else:
        raise ValueError(f"no declared prompt {name!r}")
    # Render before appending the field schema so printed headings remain literal.
    for key, value in {
        "collection_name": profile.collection_name,
        "collection_profile_id": profile.id,
        "schema_version": profile.schema_version,
        "specimen_term": profile.specimen_term,
    }.items():
        text = text.replace("{{" + key + "}}", value)
    text = text.rstrip()
    if name is not PromptName.FIRST_PASS_UNITS:
        text += f"\n\nThe label belongs to one {profile.specimen_term}."
    if name is not PromptName.LITERAL_TRANSCRIPTION:
        text += "\n\n" + render_profile(profile.fields).strip()
    rules = render_instructions(models[name], keys=keys).strip()
    if rules:
        text += "\n\n" + rules
    return ResolvedPrompt(
        name=name, text=text, requested_label="profile", served_label=None, version=None,
        resolution_reason="built_from_profile",
    )


# The pinned prompts that, on a units-path run, carry the instructions of the ontology's
# rules for their model (with_rules; application/production.py pin_dependencies).
RULED = {PromptName.LITERAL_TRANSCRIPTION: "reader", PromptName.STRUCTURED_EXTRACTION: "organiser"}


def with_rules(name: PromptName, pinned: ResolvedPrompt) -> ResolvedPrompt:
    """A units-path run's pinned prompt (RULED): the served text, then the instructions of
    the ontology's rules for its model (ontology.render_instructions), which its call sends
    as its instructions. The resolution evidence (labels, version, reason) stays the
    served text's. Any other prompt is returned as it is."""
    model = RULED.get(name)
    if model is None:
        return pinned
    from .ontology import render_instructions

    return pinned.model_copy(update={"text": pinned.text + "\n\n" + render_instructions(model).strip()})


def resolve_prompt(
    name: PromptName,
    inputs: CollectionPromptInputs,
    *,
    label: str | None = None,
    targeting_key: str | None = None,
) -> ResolvedPrompt:
    """Resolve a managed prompt and retain the served version as run evidence.

    For FIRST_PASS_UNITS, plain CollectionPromptInputs get the units text (units_ontology) as
    `ontology`; FirstPassUnitsPromptInputs are used as given."""
    requested_label = label or os.getenv("LOGFIRE_PROMPT_LABEL", "development")
    if name is PromptName.FIRST_PASS_UNITS and not isinstance(inputs, FirstPassUnitsPromptInputs):
        inputs = FirstPassUnitsPromptInputs(**inputs.model_dump(), ontology=units_ontology())
    variable = PROMPT_VARIABLES[name]
    with variable.get(
        inputs,
        targeting_key=targeting_key or inputs.collection_profile_id,
        attributes={
            "collection_profile_id": inputs.collection_profile_id,
            "schema_version": inputs.schema_version,
        },
        label=requested_label,
    ) as resolved:
        return ResolvedPrompt(
            name=name,
            text=resolved.value,
            requested_label=requested_label,
            served_label=resolved.label,
            version=resolved.version,
            resolution_reason=resolved.reason,
        )
