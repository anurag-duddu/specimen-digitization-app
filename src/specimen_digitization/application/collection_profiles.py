"""Immutable profile snapshots and explicit mappings; authorization belongs to API."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from hashlib import sha256
from itertools import islice
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from .domain import MANDATORY, ExecutionPolicy, StageCostReservations


class FrozenRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class CollectionNode(FrozenRecord):
    id: str = Field(min_length=1)
    parent_id: str | None = None
    name: str = Field(min_length=1)


class LanguageHandlingRule(FrozenRecord):
    version: Literal["language-handling-v1"] = "language-handling-v1"
    unknown: Literal["unmeasured", "review"] = "unmeasured"
    mixed: Literal["unmeasured", "review"] = "review"
    conflicting: Literal["unmeasured", "review"] = "review"


class PolicyReference(FrozenRecord):
    id: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=100)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Sam3Parameters(FrozenRecord):
    """What the SAM 3 service applies (LANE.md T3). Unset values keep the previous
    contract and are omitted, so older settings keep their bytes."""

    label_threshold: float | None = Field(
        default=None, gt=0, lt=1, exclude_if=lambda value: value is None
    )
    mask_threshold: float | None = Field(
        default=None, gt=0, lt=1, exclude_if=lambda value: value is None
    )
    # Detections are recorded down to this score, for calibration; only those at
    # or above the label threshold become regions.
    record_floor: float | None = Field(
        default=None, gt=0, lt=1, exclude_if=lambda value: value is None
    )
    max_detections: int | None = Field(
        default=None, ge=1, le=64, exclude_if=lambda value: value is None
    )
    cross_check_concept: str | None = Field(
        default=None, min_length=1, max_length=100, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def floor_below_threshold(self):
        if self.record_floor is not None and self.record_floor > (
            self.label_threshold or 0.5
        ):
            raise ValueError("the recording floor cannot exceed the label threshold")
        return self

    def applied(self) -> dict:
        """The values the service applies, with the previous contract's defaults."""
        label = self.label_threshold or 0.5
        return {
            "label_threshold": label,
            "mask_threshold": self.mask_threshold or 0.5,
            "record_floor": self.record_floor or label,
            "max_detections": self.max_detections or 64,
            "cross_check_concept": self.cross_check_concept,
        }


class NestedDuplicateRule(FrozenRecord):
    """The same label boxed twice, one box drawn inside the other (the label
    finder's outer card and inner frame): two label regions count as one label
    when at least `min_containment` of the smaller box's area lies inside the
    larger and their IoU is at least `min_iou`. Both values are set together.
    A provisional value by the coordinator's ruling of 2026-11-21 (lane L3),
    not an owner sign-off."""

    min_containment: float = Field(gt=0, le=1)
    min_iou: float = Field(gt=0, le=1)


class CoverageRule(FrozenRecord):
    """G15's automatic label-coverage check (LANE.md T3). The values are the
    approved starting values; the owner signs off the final ones after the lab."""

    version: Literal["coverage-check-v1"] = "coverage-check-v1"
    min_label_regions: int = Field(ge=0, le=64)
    max_label_regions: int = Field(ge=1, le=64)
    # Label regions overlapping at this IoU or more count as one label.
    merge_iou: float = Field(gt=0, le=1)
    # Cross-check detections at this score or more must lie inside the labels.
    cross_check_threshold: float = Field(gt=0, lt=1)
    min_inside_fraction: float = Field(gt=0, le=1)
    # A label region whose shorter side is under this share of the image's
    # shorter side is not counted in the label-region count; it is still
    # stored, read and shown. A provisional value by the coordinator's ruling of
    # 2026-11-21 (a label-finder artefact: thin strips along the image edge),
    # not an owner sign-off. A rule without it counts every region.
    min_region_short_side_fraction: float | None = Field(
        default=None, gt=0, lt=1, exclude_if=lambda value: value is None
    )
    # Two label regions that are one box inside the other count once (see
    # NestedDuplicateRule). A rule without it counts as merge_iou alone does.
    nested_duplicate: NestedDuplicateRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What the check does when the label finder answers with no region at all
    # (collections program, 2026-12-03: label photos in which the label fills the
    # frame, so there is nothing to separate it from). "whole_frame_held": the
    # whole photo becomes the one region, so the readers read it, and the
    # coverage stays unconfirmed, so the record is held for a person. A rule
    # without it leaves such a photo unread, as before. Only a profile that
    # declares its fields may carry it (CollectionProfile.declared_whole).
    no_region: Literal["whole_frame_held"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def ordered_range(self):
        if self.min_label_regions > self.max_label_regions:
            raise ValueError("coverage range must not be empty")
        return self


class SegmentationSettings(FrozenRecord):
    version: Literal["sam3-settings-v1"] = "sam3-settings-v1"
    adapter_version: Literal["sam3-http-v1"] = "sam3-http-v1"
    model_id: Literal["facebook/sam3"] = "facebook/sam3"
    model_revision: Literal["3c879f39826c281e95690f02c7821c4de09afae7"] = (
        "3c879f39826c281e95690f02c7821c4de09afae7"  # pragma: allowlist secret
    )
    prompt: str = Field(min_length=1, max_length=1000)
    parameters: Sam3Parameters = Field(default_factory=Sam3Parameters)
    coverage: CoverageRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class DateRules(FrozenRecord):
    """Versioned date interpretation (G24); the date parser stamps what it applied."""

    version: Literal["date-rules-v1"] = "date-rules-v1"
    # A two-digit year reads as this century; None keeps such a year partial.
    two_digit_year_century: int | None = Field(
        default=None, ge=100, le=9900, multiple_of=100
    )
    # G29: a Roman numeral I to XII in the month position is that month.
    roman_numeral_months: bool = False


# The fields of the insect profile that a profile declaring its own fields may
# also carry: each keeps the evidence rules written against its key (the place
# levels, the collecting dates, the collectors).
SHARED_FIELD_KEYS = frozenset({
    "country", "province_state", "county", "city", "precise_location",
    "date_visited_from", "date_visited_to", "collectors",
})
# Shared keys whose rules read one another (a place's parents, an end date
# given from its start): a profile that carries one key of a group carries
# the whole group.
SHARED_FIELD_GROUPS = (
    frozenset({"country", "province_state", "county", "city", "precise_location"}),
    frozenset({"date_visited_from", "date_visited_to"}),
)
# Keys only the insect profile carries (domain.MANDATORY without the shared
# ones). Their rules are written for an insect slide: the catalogue number's
# form and its Parties IRN, a Habitat that reads a host, a taxon looked up
# inside class Insecta with its determination text and date, and elevations and
# a collection method no label of the collections surveyed so far is known to
# need. Another profile holds such a value under a key of its own.
INSECT_ONLY_FIELD_KEYS = frozenset({
    "fmnh_ins_number", "collection_code", "habitat", "identified_by_irn",
    "taxon", "verbatim_dts", "date_identified", "collection_method",
    "elevation_from_m", "elevation_to_m", "elevation_from_ft", "elevation_to_ft",
})


class FieldSpec(FrozenRecord):
    """One field of a profile that declares its own fields (collections program,
    2026-12-03; grounding: label-inventory.md).

    `kind` says which rules settle it: "identifier" is the profile's catalogue
    number (CatalogueNumberRule); "text" is the label's own wording, copied and
    never interpreted; "shared" is a key of SHARED_FIELD_KEYS, settled by the
    rules the insect profile's field of that key has. `meaning` is what the
    field holds, in a sentence a model's instructions carry; `headings` are the
    printed headings this collection's labels put before it, exactly as printed.
    `group` is where the record screen shows it. `sources` are the collection's
    own lookup sources its expert may also ask, by source id, beyond those its
    kind already has (field_research.contracts.field_tools)."""

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(min_length=1, max_length=80)
    kind: Literal["identifier", "text", "shared"]
    meaning: str = Field(min_length=1, max_length=600)
    headings: tuple[str, ...] = ()
    group: Literal["ids", "collection", "date", "taxa", "other"] = "other"
    sources: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def kind_fits_key(self):
        if any(re.fullmatch(r"[a-z][a-z0-9_]{0,63}", source) is None for source in self.sources):
            raise ValueError("a source is named by its id")
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("a source is named once")
        if self.sources:
            from specimen_digitization.field_research.collection_sources import (
                SOURCE_TABLE,
            )

            known = {source.id: source for source in SOURCE_TABLE}
            if self.kind != "text":
                raise ValueError("only a text field may name lookup sources")
            if any(source != "gbif" and (source not in known or known[source].not_ready)
                   for source in self.sources):
                raise ValueError("a field names only known, ready lookup sources")
        if (self.kind == "shared") != (self.key in SHARED_FIELD_KEYS):
            raise ValueError("a shared field is one of the shared keys, and only those are shared")
        if self.key in INSECT_ONLY_FIELD_KEYS:
            raise ValueError("an insect-only key cannot be declared by another profile")
        if any(not heading.strip() or len(heading) > 80 for heading in self.headings):
            raise ValueError("a heading is one to 80 characters")
        return self


class CatalogueNumberRule(FrozenRecord):
    """How a collection writes its catalogue number (label-inventory.md): the
    series letters before the digits ("PE", "P", "UC"), or none.

    A number is: an optional museum lead-in ("FMNH"), then one of `prefixes`
    (letters in any case, a full stop allowed after each: "U.C."), then
    `min_digits` to `max_digits` digits; with `prefix_after`, the series may
    follow the digits instead ("56649 UC"). With `bare`, the digits alone are
    a number too. Nothing else may stand in the literal. The value is the
    series in capitals, one space, and the digits as written; a bare number's
    is its digits. Leading zeros are kept."""

    version: Literal["catalogue-number-rule-v1"] = "catalogue-number-rule-v1"
    # The profile's identifier field.
    field: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    prefixes: tuple[str, ...] = ()
    prefix_after: bool = False
    bare: bool = False
    min_digits: int = Field(ge=1, le=12)
    max_digits: int = Field(ge=1, le=12)

    @model_validator(mode="after")
    def a_number_has_a_form(self):
        if self.min_digits > self.max_digits:
            raise ValueError("the digit range must not be empty")
        if any(not (1 <= len(p) <= 6 and p.isascii() and p.isalpha() and p.isupper()) for p in self.prefixes):
            raise ValueError("a series prefix is one to six capital letters")
        if len(set(self.prefixes)) != len(self.prefixes):
            raise ValueError("a series prefix is named once")
        if not self.prefixes and not self.bare:
            raise ValueError("a catalogue number needs a series prefix or the bare form")
        if self.prefix_after and not self.prefixes:
            raise ValueError("only a series prefix can follow the digits")
        return self

    def read(self, literal: str) -> str | None:
        """The catalogue number a literal writes, as the record holds it, or None
        when the literal is not one whole number of this rule's form."""
        flags = re.ASCII | re.IGNORECASE
        number = rf"[0-9]{{{self.min_digits},{self.max_digits}}}"
        text = re.sub(r"^FMNH[ \t.#:-]*", "", literal.strip(), count=1, flags=flags)
        for prefix in self.prefixes:
            series = "".join(rf"{letter}\.?" for letter in prefix)
            forms = [rf"{series}[ \t]*(?P<digits>{number})"]
            if self.prefix_after:
                forms.append(rf"(?P<digits>{number})[ \t]*{series}")
            for form in forms:
                if match := re.fullmatch(form, text, flags):
                    return f"{prefix} {match['digits']}"
        if self.bare and re.fullmatch(number, text, flags):
            return text
        return None

    def numbers(self, line: str) -> list[tuple[int, int, str]]:
        """Every whole number of this rule's form one line writes: where its text
        starts and ends in the line, and the number it reads as. A number is at
        most three words (FMNH, series, digits, or digits, series); a number that
        lies inside a longer one ("12345" in "PE 12345") is not listed, and a mark
        at its edge ("(PE 12345)," ) is not part of its text. A number stands apart
        (_stands_apart): a space, the line's edge or a plain mark is on each side of
        it. Anything else beside it makes it part of a longer identifier or of a form
        the rule does not name, and it is not listed: "183446/1", "183446-2",
        "-22066-", "183446?", a letter of any script ("183446\u03b1"). So two readers
        that write "183446/1" and "183446/2" do not both write "183446". Two whole
        numbers joined to each other by a stroke or a hyphen are both listed ("PE
        12345/P 23456", a range "183446-183450")."""
        marks = ".,;:()[]{}\"'"
        words = list(re.finditer(r"[A-Za-z0-9.#]+", line))
        spans: list[tuple[int, int, int, int, str]] = []
        for first, word in enumerate(words):
            for last in words[first:first + 3]:
                text = line[word.start():last.end()]
                literal = text.strip(marks)
                if value := self.read(literal):
                    start = word.start() + len(text) - len(text.lstrip(marks))
                    spans.append((word.start(), last.end(), start, start + len(literal), value))
        while True:
            starts, ends = {span[0] for span in spans}, {span[1] for span in spans}
            kept = [span for span in spans if _stands_apart(line, span[0], span[1], starts, ends)]
            if len(kept) == len(spans):
                break
            spans = kept
        # A number that holds another starts at most two words before it, and each word starts
        # at most three: it is one of the eight spans listed before it or the two after.
        return [(start, end, value) for at, (low, high, start, end, value) in enumerate(spans) if not any(
            a <= low and high <= b and (a, b) != (low, high) for a, b, *_ in spans[max(0, at - 8):at + 3])]

    def written(self, number: str, line: str) -> list[tuple[int, int, bool]]:
        """Every place one line writes `number` (a value `read` gives): where, and whether
        it is whole there. Each whole number of the line that reads as `number` is a place
        (numbers), in every spelling and spacing `read` takes, because the same reading
        finds it. Every other place the line writes the number's characters is not whole:
        the series as `read` takes it (any case, a full stop after a letter), any run of
        characters that are no letter or digit, and the digits; or the digits alone for a
        bare number. So "P10018/1", "P10018a", "P 100189", "XP 10018" and "P-10018" (a
        form `read` does not take) each write P 10018 and not whole; "Field No. P10018"
        and "Field No. P    10018" write it whole, and what the line says about it is the
        caller's to read (writes, checks.OTHER_NUMBER)."""
        series, _, digits = number.rpartition(" ")
        letters = "".join(rf"{re.escape(letter)}\.?" for letter in series)
        between = r"[^0-9A-Za-z\n]*"
        forms = [rf"{letters}{between}{re.escape(digits)}" if series else re.escape(digits)]
        if series and self.prefix_after:
            # The series after the digits ends there: "1035 # pieces" does not write "1035 P".
            forms.append(rf"{re.escape(digits)}{between}{letters}(?![A-Za-z])")
        places = {(start, end): True for start, end, value in self.numbers(line) if value == number}
        starts = {start for start, _ in places}
        inside = {at for start, end in places for at in range(start, end)}
        for form in forms:
            for match in re.finditer(form, line, re.ASCII | re.IGNORECASE):
                # A match that starts in a whole number, or holds the start of one, is that number's place.
                if match.start() not in inside and starts.isdisjoint(range(*match.span())):
                    places[match.span()] = False
        return [(start, end, held) for (start, end), held in sorted(places.items())]

    def writes(self, text: str, literal: str, headings: Sequence[str] = ()) -> bool:
        """Whether a reading writes `literal` as a whole number of this rule's form: on one
        of its lines, exactly where `numbers` finds a number (after the museum's lead-in FMNH,
        if it stands there), so never digits from inside a longer run ("394548" in
        "39454899"), a longer number or a longer identifier ("183446/1"). And it stands
        there as this field's own number (own)."""
        for line in text.splitlines():
            for start, end, _ in self.numbers(line):
                written = line[start:end]
                # The museum's own lead-in before the number ("FMNH P 10018") is not part of it.
                if written != literal and not (written.endswith(literal) and re.fullmatch(
                        r"FMNH[ \t.#:-]*", written[:len(written) - len(literal)], re.ASCII | re.IGNORECASE)):
                    continue
                if self.own(line, start, end, headings):
                    return True
        return False

    def own(self, line: str, start: int, end: int, headings: Sequence[str] = ()) -> bool:
        """Whether the whole number at line[start:end] (a place `numbers` gives) stands
        there as this field's own number. Nothing but the number's own words stands
        attached before it on the line: the words that lead up to it with no letter, digit,
        comma, semicolon, bracket or quotation mark between (_words_before) are, read in order,
        whole phrases (_own_words): the field's printed headings, the museum's names and
        plain words for a number (NUMBER_WORDS). A word of a phrase is not the phrase:
        "Field" is not "Field Museum", so "Field Nr. 12345" is refused. Any other word
        there may say the number is something else: another series or institution ("PE
        12345", "USNM No. 12345"), an accession or a loan ("Accession No. 12345", "Loan:
        12345"), across whatever marks stand between ("USNM: # 12345", "USNM - 12345").
        Only a comma, a semicolon, a bracket or a quotation mark ends what is attached
        ("Illinois, 12345"). The museum's name may stand around the number, as its tags print it
        ("Chicago Natural 12345 History Museum"). A number written as digits alone is also
        not before two to five capital letters that are no word of those phrases, across
        the same marks ("12345 UC", "12345 - UC"): they read as a series.

        Only this place is read, and after the number only that series. A line that
        writes the number twice is asked twice: "USNM P 10018, No. P 10018" writes it once
        as another collection's."""
        names = [_tokens(phrase) for phrase in MUSEUM_NAMES]
        phrases = {*names, *(_tokens(phrase) for phrase in (*NUMBER_WORDS, *headings))} - {()}
        after = tuple(_token(word[0]) for word in islice(_WORD_AT.finditer(line, end), max(map(len, names))))
        if not _own_words(_words_before(line, start), after, phrases, names):
            return False
        series = _SERIES_AFTER.match(line, end)
        return not ((self.read(line[start:end]) or "").isdigit() and series
            and re.fullmatch(r"(?:[A-Z]\.?){2,5}", series[1])
            and _token(series[1]) not in {word for phrase in phrases for word in phrase})

    def alone(self, literal: str, headings: Sequence[str]) -> str | None:
        """The one catalogue number a literal writes when everything else in it is
        the field's own printed heading or the museum's name: "No. 251836" under
        the heading "No." and "FIELD MUSEUM 394548 NATURAL HISTORY" are their
        numbers. None for a literal that is already a number, that writes no
        number or more than one, or that holds any other word or digit ("Field
        No. 12345", "Acc. No. 12345", "No. 12345 1923"): what stands beside the
        number may say it is another kind of number, so it is never cut out."""
        if self.read(literal) is not None:
            return None
        if re.search(r"[^\w\s.,;:()\[\]{}\"'#]", literal):
            # A mark that is no plain punctuation ("?", "=", a stroke or a hyphen beside the
            # heading) may qualify the number: nothing is cut out of such a literal.
            return None
        numbers: list[str] = []
        rest: list[str] = []
        for line in literal.splitlines():
            found = self.numbers(line)
            numbers += [line[start:end] for start, end, _ in found]
            for start, end, _ in reversed(found):
                line = line[:start] + " " + line[end:]
            rest.append(line)
        if len(numbers) != 1:
            return None
        phrases = sorted({tuple(_words(phrase)) for phrase in (*MUSEUM_NAMES, *headings)} - {()},
            key=len, reverse=True)
        words = _words(" ".join(rest))
        at = 0
        while at < len(words):
            phrase = next((p for p in phrases if tuple(words[at:at + len(p)]) == p), None)
            if phrase is None:
                return None
            at += len(phrase)
        return numbers[0]


# How the museum's own name stands printed around a catalogue number on its labels.
MUSEUM_NAMES = ("Chicago Natural History Museum", "Field Museum of Natural History", "Field Museum",
    "Natural History", "FMNH")


# Plain words for a number, which say nothing of its kind ("No. 12345", "Cat. No. 12345").
NUMBER_WORDS = ("No.", "Nr.", "Number", "Cat. No.", "Catalog No.", "Catalogue No.", "Catalog Number",
    "Catalogue Number")
# What may join two whole numbers to each other: a stroke, a hyphen or a dash.
_JOINS = "/\\-\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
# The plain marks that may stand directly beside a number.
_EDGE_MARKS = ".,;:()[]{}\"'"
# The most words that may lead up to a number on its line. The longest a label prints is
# the museum's name, a heading and a word for a number, well under this many.
_LEAD_WORDS = 16
# The most letters, digits and full stops in a row that a word before a number is looked for
# in: room for _LEAD_WORDS words of 31 characters joined by full stops. A longer run is no
# label's word (a reader stuck on "a.a.a." writes one) and is refused as too many words.
_WORD_CHARS = 512
# A word (an acronym with its full stops is one word) and what attaches it to what follows:
# every character that is no letter or digit, in any number and order, except the marks that
# end a run of words (_ENDS_WORDS: a comma, a semicolon, a bracket, a quotation mark). So a
# space of any kind (a no-break one, as _stands_apart reads the number's own sides), a full
# stop, a colon, a number sign, a hyphen, a dash, a stroke, an equals sign and any other
# sign attach: "USNM: # 12345", "USNM - 12345" and "USNM = 12345" are led up to by "USNM".
_WORD = r"(?:[^\W_]\.){2,}|[^\W_]+"
_WORD_AT = re.compile(_WORD)
_ENDS_WORDS = ",;()[]{}\"'"
# The masculine ordinal is a letter to Python; standing apart after a word it is a mark, as
# the number sign is ("No. \u00ba 12345").
_ORDINAL = "\u00ba"
_ATTACHED = re.compile(rf"({_WORD})(?:[^\w{re.escape(_ENDS_WORDS)}]|[_{_ORDINAL}])*$")
# The letters that may read as a series directly after a number written as digits alone.
_SERIES_AFTER = re.compile(rf"(?:[^\w{re.escape(_ENDS_WORDS)}]|_)*([A-Za-z.]+)")


def _stands_apart(line: str, low: int, high: int, starts: set[int], ends: set[int]) -> bool:
    """Whether the text at line[low:high] has, on each side, a space, the line's edge or a
    plain mark (_EDGE_MARKS), or one of _JOINS with a whole number directly beyond it (one
    that ends at an offset of `ends` before it, or starts at one of `starts` after it)."""
    before = line[low - 1] if low else " "
    after = line[high] if high < len(line) else " "
    return ((before.isspace() or before in _EDGE_MARKS or (before in _JOINS and low - 1 in ends))
        and (after.isspace() or after in _EDGE_MARKS or (after in _JOINS and high + 1 in starts)))


def _token(word: str) -> str:
    """A word casefolded, an acronym without its full stops ("F.M.N.H." is "fmnh")."""
    return word.replace(".", "").casefold()


def _tokens(text: str) -> tuple[str, ...]:
    """A text's words in order (_token), without its marks."""
    return tuple(_token(word) for word in re.findall(_WORD, text))


def _words_before(line: str, end: int) -> tuple[str, ...]:
    """The words that lead up to line[:end], each attached to what follows it (_ATTACHED),
    in reading order, as _tokens gives words. Another mark, or the line's start, ends the
    run. Never more than one word past _LEAD_WORDS: _own_words refuses that many, so a
    reader that repeats a heading without end costs no more to read. More than _WORD_CHARS
    letters, digits and full stops in a row are given as that many words too, unread."""
    found: list[str] = []
    while len(found) <= _LEAD_WORDS:
        # A word and what attaches it are the word's letters, digits and full stops, then
        # only what attaches (nothing that is a letter, a digit or one of _ENDS_WORDS): no
        # match starts before the run of those that ends here, so the search starts there
        # and a long line is not read again for every word.
        low = end
        while low and (line[low - 1] == _ORDINAL or not (line[low - 1].isalnum() or line[low - 1] in _ENDS_WORDS)):
            low -= 1
        high = low
        while low and (line[low - 1] == "." or line[low - 1].isalnum()):
            low -= 1
            if high - low > _WORD_CHARS:
                return ("",) * (_LEAD_WORDS + 1)
        match = _ATTACHED.search(line, low, end)
        if match is None:
            break
        found.append(_token(match[1]))
        end = match.start()
    return tuple(reversed(found))


def _own_words(before: tuple[str, ...], after: tuple[str, ...], phrases: set[tuple[str, ...]],
        names: Sequence[tuple[str, ...]]) -> bool:
    """Whether the words before a number are, in order, whole `phrases`, the last of them
    possibly the start of one of the museum's `names` that the words after the number
    finish ("Chicago Natural" before, "History Museum" after). True for no word, False for
    more than _LEAD_WORDS of them: no label leads up to its number with that many."""
    if len(before) > _LEAD_WORDS:
        return False
    # Every place whole phrases can end at, read from the first word on, without recursion.
    reached = {0}
    for at in range(len(before) + 1):
        if at not in reached:
            continue
        rest = before[at:]
        if not rest or any(len(rest) < len(name) and name[:len(rest)] == rest
                and after[:len(name) - len(rest)] == name[len(rest):] for name in names):
            return True
        reached.update(at + len(phrase) for phrase in phrases if rest[:len(phrase)] == phrase)
    return False


def _words(text: str) -> list[str]:
    """A text's words and numbers, casefolded, without its marks."""
    return re.findall(r"[^\W_]+", text.casefold())


class ImageTokens(FrozenRecord):
    """A route's documented image-token rule (LANE.md T2b; PLAN 4.3)."""

    # One token per square this many pixels a side.
    pixels_per_token: int = Field(ge=1, le=1024)
    # The model's documented maximum for one image; the provider downsamples above it.
    max_tokens: int | None = Field(default=None, ge=1)
    # Where the rule is documented.
    source: str = Field(min_length=1, max_length=500)


class ModelPrice(FrozenRecord):
    """A route's price in micro-dollars per million tokens (LANE.md T2c)."""

    input_micros_per_million: int = Field(ge=0, le=10**12)
    output_micros_per_million: int = Field(ge=0, le=10**12)
    # What the provider charges for an input token it served from its prompt
    # cache, when it publishes a rate for that. Only a request whose answer
    # reports its cached tokens is priced with it; a reservation never is.
    cached_input_micros_per_million: int | None = Field(
        default=None, ge=0, le=10**12, exclude_if=lambda value: value is None
    )
    # The route's context length: no request's input can exceed it (PLAN 4.3).
    context_tokens: int | None = Field(
        default=None, ge=1, le=10**8, exclude_if=lambda value: value is None
    )
    # The route's documented image-token rule, when it has one.
    image_tokens: ImageTokens | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The pipeline's own bounds on one request, when it sets them: a request
    # whose input could exceed `max_input_tokens` is refused before it is sent,
    # each answer is capped at `max_output_tokens`, and the call reserves these
    # in place of the context length (the first pass; lane_reservations).
    max_input_tokens: int | None = Field(
        default=None, ge=1, le=10**8, exclude_if=lambda value: value is None
    )
    max_output_tokens: int | None = Field(
        default=None, ge=1, le=10**6, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def bounds_fit_the_context(self):
        if self.max_input_tokens is not None and (
            self.context_tokens is None or self.max_input_tokens > self.context_tokens
        ):
            raise ValueError("a request's input bound must fit the route's context length")
        if (self.cached_input_micros_per_million or 0) > self.input_micros_per_million:
            raise ValueError("a cached input token cannot cost more than an input token")
        return self


class ServicePrice(FrozenRecord):
    """A Cloud Run service's size and rates, in micro-dollars per million units.

    The first three rates are Cloud Run's request-based ones, which size the
    service's reservation. A service billed by instance (CPU always allocated)
    also names its instance-based rates, which have no request fee: its
    settled cost is its instance time at those (lane_costs.segmentation_instance_cost).
    """

    vcpus: float = Field(gt=0, le=64)
    memory_gib: float = Field(gt=0, le=512)
    vcpu_micros_per_million_seconds: int = Field(ge=0, le=10**12)
    gib_micros_per_million_seconds: int = Field(ge=0, le=10**12)
    request_micros_per_million: int = Field(default=0, ge=0, le=10**12)
    instance_vcpu_micros_per_million_seconds: int | None = Field(
        default=None, ge=0, le=10**12, exclude_if=lambda value: value is None
    )
    instance_gib_micros_per_million_seconds: int | None = Field(
        default=None, ge=0, le=10**12, exclude_if=lambda value: value is None
    )


class PriceList(FrozenRecord):
    """Pinned prices for every paid call; changed only by a reviewed edit (T2c)."""

    version: str = Field(min_length=1, max_length=64)
    as_of: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    sources: tuple[str, ...] = Field(min_length=1)
    models: dict[str, ModelPrice] = Field(default_factory=dict)
    segmentation: ServicePrice | None = None
    tools: dict[str, int] = Field(default_factory=dict)


class ProgramAllowance(FrozenRecord):
    """The program's model allowance across all runs (LANE.md T2b; G9, G30)."""

    allowance_micros: int = Field(gt=0, le=2**53 - 1)
    # The public tree key of the collection whose scope holds the ledger.
    ledger_collection: str = Field(min_length=1, max_length=64)


class UprightRule(FrozenRecord):
    """The upright turn of each label the label finder returns (application/upright.py;
    collections program, 2026-12-04: 54 of 60 Economic Geology label photos were shot
    sideways, and 29 of the 60 cleared when the files were turned upright, 3 as shot).

    After segmentation, each of the run's first `max_regions` labels is shown once to the
    reader `route` (one of the profile's readers, at its pinned price), which says which
    quarter turn stands its writing upright; a confident answer is stored as the region's
    turn. Only a profile that declares its fields may carry it
    (CollectionProfile._validate_declared_fields), so no insect run is ever asked."""

    version: Literal["upright-turn-v1"] = "upright-turn-v1"
    route: str = Field(min_length=1, max_length=100)
    # At most six: each call has its own deadline, and together they fit the step's
    # (upright_step.CALL_SECONDS under the run's external timeout and lease).
    max_regions: int = Field(ge=1, le=6)


class ProcessingPolicy(FrozenRecord):
    """The collection's allowance for one run, copied into each requested run."""

    run_cost_limit_micros: int = Field(gt=0, le=2**53 - 1)
    stage_cost_micros: StageCostReservations
    # Optional overrides of the run's token and weighted-call limits (LANE.md T4).
    max_tokens: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    max_external_calls: int | None = Field(
        default=None, ge=1, le=1000, exclude_if=lambda value: value is None
    )
    # Segmentation's two concepts need longer than a reader (LANE.md T3).
    external_timeout_seconds: float | None = Field(
        default=None, gt=0, le=600, exclude_if=lambda value: value is None
    )
    reader_timeout_seconds: float | None = Field(
        default=None, gt=0, exclude_if=lambda value: value is None
    )
    lease_seconds: float | None = Field(
        default=None, gt=0, le=900, exclude_if=lambda value: value is None
    )
    program_allowance: ProgramAllowance | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    price_list: PriceList | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Absent from every definition that has none, so their bytes and digests hold.
    upright: UprightRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def timeouts_fit_the_lease(self):
        defaults = ExecutionPolicy()
        external = self.external_timeout_seconds or defaults.external_timeout_seconds
        lease = self.lease_seconds or defaults.lease_seconds
        if lease < external + 30 or (self.reader_timeout_seconds or 0) > external:
            raise ValueError("allowance timeouts must fit the run's lease")
        return self


class GbifScopeRule(FrozenRecord):
    """The classification boundary a declared collection pins for GBIF."""

    kingdom: str = Field(min_length=1)
    class_name: str | None = Field(default=None, min_length=1)


class CollectionProfile(FrozenRecord):
    id: str = Field(min_length=1)
    version: str = Field(min_length=1)
    collection_id: str = Field(min_length=1)
    state: Literal[
        "draft", "testing", "approved", "active", "deprecated", "revoked"
    ] = "draft"
    synthetic: bool = False
    schema_version: str = Field(min_length=1)
    mandatory_fields: tuple[str, ...]
    optional_fields: tuple[str, ...] = ()
    not_applicable_fields: tuple[str, ...] = ()
    prompt_set: str = Field(min_length=1)
    model_routes: tuple[str, ...]
    segmentation_policy: str = Field(min_length=1)
    tools: tuple[str, ...]
    data_sources: tuple[str, ...]
    validators: tuple[str, ...]
    scoring_policy: str = Field(min_length=1)
    clearance_policy: str = Field(min_length=1)
    allowed_input_formats: tuple[Literal["JPEG", "PNG", "TIFF", "HEIC", "DNG", "MPO"], ...] = (
        "JPEG",
        "PNG",
    )
    classification_confirmation_required: bool = True
    institutional_policy_approved: bool = False
    semantics_confirmed: bool = False

    language_handling: LanguageHandlingRule = Field(
        default_factory=LanguageHandlingRule
    )
    scoring_policy_ref: PolicyReference | None = None
    segmentation_settings: SegmentationSettings | None = None
    # Absent from every definition that has none, so their bytes and digests hold.
    processing: ProcessingPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Tool ids per field, in call order; a field with none is transcribed as seen.
    field_tools: dict[str, tuple[str, ...]] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    first_pass_route: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    harness_route: str | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )
    date_rules: DateRules | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    gbif_scope: GbifScopeRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What a profile that declares its own fields carries (collections program,
    # 2026-12-03). The insect profile carries none of them, so its bytes, its
    # digest and every run pinned to it are unchanged, and each stage reads
    # `declares_fields` to keep the insect path as it is.
    # The collection's name as a model's instructions say it ("Fossil Invertebrates").
    collection_name: str | None = Field(
        default=None, min_length=1, max_length=80, exclude_if=lambda value: value is None
    )
    # What one specimen of it is called there ("fossil invertebrate specimen").
    specimen_term: str | None = Field(
        default=None, min_length=1, max_length=80, exclude_if=lambda value: value is None
    )
    # One entry per mandatory and optional field, in the profile's field order.
    fields: tuple[FieldSpec, ...] = Field(default=(), exclude_if=lambda value: not value)
    catalogue_number: CatalogueNumberRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The optional fields that may clear as "not on the label" (owner decision A,
    # 2026-10-09: "clearing as not on the label is fine"); never the identifier.
    # A profile that declares its fields pins its list here; the insect
    # profile's stays in field_research.contracts.NOT_ON_LABEL, keyed by its id
    # and version, because its pinned snapshots cannot gain a key.
    not_on_label_fields: tuple[str, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @property
    def declares_fields(self) -> bool:
        """Whether the profile declares its own fields (`fields`); the insect
        profile does not, and every stage then works as it did before."""
        return bool(self.fields)

    def field_spec(self, key: str) -> FieldSpec | None:
        """The declared field `key`, or None (always None on the insect profile)."""
        return next((spec for spec in self.fields if spec.key == key), None)

    @model_serializer(mode="wrap")
    def preserve_legacy_serialization(self, handler):
        value = handler(self)
        # Historical definitions predate these fields. Do not change their bytes
        # or digest merely by loading them through the additive schema.
        for key in ("language_handling", "scoring_policy_ref", "segmentation_settings"):
            if key not in self.model_fields_set:
                value.pop(key, None)
        return value

    @property
    def digest(self) -> str:
        # Canonical JSON, like every pinned digest (storage.digest): a snapshot
        # comes back from Data Connect with its keys sorted, and the digest a
        # run pinned must survive that.
        from .storage import digest

        return digest(self.model_dump(mode="json"))

    @model_validator(mode="after")
    def validate_fields(self):
        fields = (
            self.mandatory_fields + self.optional_fields + self.not_applicable_fields
        )
        if len(fields) != len(set(fields)) or any(not f.strip() for f in fields):
            raise ValueError("field groups must be nonblank and disjoint")
        if len(set(self.model_routes)) < 2:
            raise ValueError("two independent model routes required")
        # Lazy, like storage.digest: collection_profiles stays light to import.
        from .review_risk import MAX_LABEL_READINGS

        if len(self.model_routes) > MAX_LABEL_READINGS:
            # The first pass could letter 26 readers, but every pair of a
            # label's readings is risk-scored, and that measure takes this many.
            raise ValueError(
                f"a profile names at most {MAX_LABEL_READINGS} readers "
                "(the label risk budget)"
            )
        if not set(self.field_tools) <= set(fields) or any(
            tool not in self.tools for tools in self.field_tools.values() for tool in tools
        ):
            raise ValueError("field tools must name profile fields and profile tools")
        prices = self.processing.price_list if self.processing else None
        routes = {*self.model_routes, self.first_pass_route, self.harness_route} - {None}
        if prices and (not routes <= set(prices.models) or prices.segmentation is None):
            raise ValueError("the price list must price every route and the segmentation")
        crop_routes = {*self.model_routes, self.first_pass_route} - {None}
        if prices and any(prices.models[r].context_tokens is None for r in crop_routes):
            raise ValueError(
                "the price list must give the context length of every route that reads crops"
            )
        self._validate_declared_fields()
        return self

    def _validate_declared_fields(self) -> None:
        """A profile declares its own fields whole or not at all."""
        declared = (self.collection_name, self.specimen_term, self.catalogue_number)
        if not self.fields:
            settings = self.segmentation_settings
            whole_frame = settings is not None and settings.coverage is not None and settings.coverage.no_region
            upright = self.processing is not None and self.processing.upright is not None
            if (any(value is not None for value in declared) or self.not_on_label_fields or self.gbif_scope
                    or whole_frame or upright):
                raise ValueError("only a profile that declares its fields carries their rules")
            return
        if self.processing is not None and (rule := self.processing.upright) is not None:
            # The call is one of the profile's own readers', sized by that route's documented
            # image-token rule (upright.call_bound_micros): no other route, no unsized call.
            prices = self.processing.price_list
            price = prices.models.get(rule.route) if prices else None
            if rule.route not in self.model_routes or price is None or price.image_tokens is None:
                raise ValueError(
                    "the upright turn asks one of the profile's readers, priced with its image-token rule"
                )
        if any(value is None for value in declared):
            raise ValueError(
                "a profile that declares its fields names its collection, its specimen "
                "and its catalogue number"
            )
        if any("gbif" in spec.sources for spec in self.fields) and self.gbif_scope is None:
            raise ValueError("a profile naming GBIF must declare its scope")
        active = self.mandatory_fields + self.optional_fields
        if tuple(spec.key for spec in self.fields) != active:
            raise ValueError(
                "the declared fields are the mandatory then the optional fields, in order"
            )
        identifiers = [spec.key for spec in self.fields if spec.kind == "identifier"]
        if identifiers != [self.catalogue_number.field]:
            raise ValueError("the catalogue number's field is the profile's one identifier")
        if not set(self.not_on_label_fields) <= set(self.optional_fields) - set(identifiers):
            raise ValueError(
                "only an optional field that is not the identifier may clear as not on the label"
            )
        if len(set(self.not_on_label_fields)) != len(self.not_on_label_fields):
            raise ValueError("a field is named once")
        if any(group & set(active) not in (group, frozenset()) for group in SHARED_FIELD_GROUPS):
            raise ValueError("the place fields come together, and so do the two collecting dates")


class ResolvedProfileRules(FrozenRecord):
    profile_id: str
    profile_version: str
    profile_digest: str
    language_handling: LanguageHandlingRule
    scoring_policy_ref: PolicyReference
    segmentation_settings: SegmentationSettings


def resolve_profile_rules(
    profile: CollectionProfile,
    supported_scoring_policies: tuple[PolicyReference, ...] = (),
) -> ResolvedProfileRules:
    """Runtime boundary, separate from legacy history loading and node selection.

    The caller supplies only references resolved by its approved policy registry;
    this module does not approve policy contents or silently instantiate scoring.
    """
    if profile.scoring_policy_ref is None:
        raise ValueError("scoring_policy_reference_missing")
    matches = [
        reference
        for reference in supported_scoring_policies
        if (reference.id, reference.version)
        == (profile.scoring_policy_ref.id, profile.scoring_policy_ref.version)
    ]
    if len(matches) != 1 or matches[0].digest != profile.scoring_policy_ref.digest:
        raise ValueError("scoring_policy_reference_unresolved")
    if "language_handling" not in profile.model_fields_set:
        raise ValueError("language_handling_rule_missing")
    if profile.segmentation_settings is None:
        raise ValueError("segmentation_settings_missing")
    # Revalidate nested objects as model_copy is not a validation boundary.
    language = LanguageHandlingRule.model_validate(
        profile.language_handling.model_dump()
    )
    segmentation = SegmentationSettings.model_validate(
        profile.segmentation_settings.model_dump()
    )
    return ResolvedProfileRules(
        profile_id=profile.id,
        profile_version=profile.version,
        profile_digest=profile.digest,
        language_handling=language,
        scoring_policy_ref=profile.scoring_policy_ref,
        segmentation_settings=segmentation,
    )


class ProfileMapping(FrozenRecord):
    collection_id: str
    profile_id: str
    profile_version: str


class ProfileResolution(FrozenRecord):
    status: Literal["selected", "review"]
    reason: str
    profile: CollectionProfile | None = None


class CollectionProfileRegistry(FrozenRecord):
    version: str = Field(min_length=1)
    nodes: tuple[CollectionNode, ...]
    profiles: tuple[CollectionProfile, ...]
    mappings: tuple[ProfileMapping, ...]
    # Deployment-private collection identifiers to node ids (LANE.md T4). Never
    # serialized, so they reach no response, pin or run.
    bindings: dict[str, str] = Field(default_factory=dict, exclude=True)

    @model_validator(mode="after")
    def validate_registry(self):
        nodes = {n.id: n for n in self.nodes}
        if len(nodes) != len(self.nodes):
            raise ValueError("duplicate collection node")
        for node in self.nodes:
            seen = {node.id}
            parent = node.parent_id
            while parent is not None:
                if parent not in nodes or parent in seen:
                    raise ValueError("missing parent or cyclic hierarchy")
                seen.add(parent)
                parent = nodes[parent].parent_id
        keys = [(p.id, p.version) for p in self.profiles]
        if len(keys) != len(set(keys)):
            raise ValueError("published profile version cannot be replaced")
        if any(p.collection_id not in nodes for p in self.profiles):
            raise ValueError("profile collection missing")
        if any(not key or node not in nodes for key, node in self.bindings.items()):
            raise ValueError("collection binding names an unknown collection")
        allowances = {
            p.processing.program_allowance
            for p in self.profiles
            if p.processing and p.processing.program_allowance
        }
        if any(a.ledger_collection not in nodes for a in allowances):
            raise ValueError("program allowance ledger names an unknown collection")
        if len(allowances) > 1:
            raise ValueError("every profile must carry the same program allowance")
        return self

    def bound_collections(self, node_id: str) -> list[str]:
        """The private collection identifiers bound to a published node."""
        return sorted(key for key, node in self.bindings.items() if node == node_id)

    def resolve(
        self, collection_id: str, profile_version: str | None = None
    ) -> ProfileResolution:
        def review(reason):
            return ProfileResolution(status="review", reason=reason)

        nodes = {n.id: n for n in self.nodes}
        node = nodes.get(self.bindings.get(collection_id, collection_id))
        if node is None:
            return review("unknown_collection")
        # A collection without a mapping of its own uses its nearest mapped ancestor's.
        mappings = [m for m in self.mappings if m.collection_id == node.id]
        while not mappings and node.parent_id is not None:
            node = nodes[node.parent_id]
            mappings = [m for m in self.mappings if m.collection_id == node.id]
        if len(mappings) != 1:
            return review("missing_mapping" if not mappings else "ambiguous_mapping")
        mapping = mappings[0]
        if profile_version is not None and profile_version != mapping.profile_version:
            return review("profile_version_not_active")
        profiles = [
            p
            for p in self.profiles
            if (p.id, p.version) == (mapping.profile_id, mapping.profile_version)
        ]
        if not profiles or profiles[0].collection_id != mapping.collection_id:
            return review("missing_or_mismatched_profile")
        profile = profiles[0]
        if profile.state != "active":
            return review("profile_" + profile.state)
        return ProfileResolution(
            status="selected", reason="explicit_versioned_mapping", profile=profile
        )


# Reference generated by the evidence owner's synthetic_risk_policies() factory.
# No production scoring policy or calibration is implied.
SYNTHETIC_SCORING_POLICY = PolicyReference(
    id="synthetic-review-risk-balanced",
    version="1",
    digest="1e625be1a707fbba6cbda12e587d7442108c974dce69cb4120393fff26ef2138",  # pragma: allowlist secret
)


def insects_registry(*, synthetic: bool = False) -> CollectionProfileRegistry:
    """Draft institutional policy is never silently published by this factory."""
    runtime_rules = (
        {
            "language_handling": LanguageHandlingRule(),
            "scoring_policy_ref": SYNTHETIC_SCORING_POLICY,
            "segmentation_settings": SegmentationSettings(prompt="label"),
        }
        if synthetic
        else {}
    )
    profile = CollectionProfile(
        id="zoology_insects",
        version="synthetic-v2-runtime-rules" if synthetic else "0.1.0-draft",
        collection_id="insects",
        state="active" if synthetic else "draft",
        synthetic=synthetic,
        schema_version="insects-v1",
        mandatory_fields=MANDATORY,
        prompt_set="fmnh_insects_transcription_v1",
        model_routes=("handwriting-qwen", "handwriting-muse"),
        segmentation_policy="sam3-v1",
        tools=("taxonomy_verifier",),
        data_sources=("gbif-col-xr",),
        validators=("insects-rules-v1",),
        scoring_policy="insects-review-risk-v1",
        clearance_policy="insects-clearance-v1",
        **runtime_rules,
    )
    return CollectionProfileRegistry(
        version="insects-registry-v1",
        nodes=(CollectionNode(id="insects", name="Insects"),),
        profiles=(profile,),
        mappings=(
            ProfileMapping(
                collection_id="insects",
                profile_id=profile.id,
                profile_version=profile.version,
            ),
        ),
    )


PUBLISHED_PROFILES = Path(__file__).with_name("profiles") / "published.json"


def preview_registry(registry: CollectionProfileRegistry) -> CollectionProfileRegistry:
    """`registry` with every profile in state "testing" selectable, for local
    measurement only (the collections program's rig): each such profile is
    treated as active and mapped to its own collection, unless that collection
    already has a mapping. The API never calls this: a testing profile is not
    selected for any collection it serves (resolve: "missing_mapping")."""
    mapped = {mapping.collection_id for mapping in registry.mappings}
    preview = [p for p in registry.profiles if p.state == "testing" and p.collection_id not in mapped]
    if len({p.collection_id for p in preview}) != len(preview):
        raise ValueError("two testing profiles share a collection")
    chosen = {(p.id, p.version) for p in preview}
    profiles = tuple(
        p.model_copy(update={"state": "active"}) if (p.id, p.version) in chosen else p
        for p in registry.profiles
    )
    mappings = registry.mappings + tuple(
        ProfileMapping(collection_id=p.collection_id, profile_id=p.id, profile_version=p.version)
        for p in preview
    )
    return CollectionProfileRegistry(
        version=registry.version, nodes=registry.nodes, profiles=profiles, mappings=mappings,
        bindings=dict(registry.bindings),
    )


def published_registry(
    bindings: Mapping[str, str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> CollectionProfileRegistry:
    """The published profiles (LANE.md T4) with private collection bindings.

    The explicitly bound intake-e2e operational collection inherits Insects'
    unchanged policy. Its distinct node keeps the canonical Insects budget
    ledger binding unique without adding a test collection to the museum tree.

    With SPECIMEN_NVIDIA_STAGES on (``environ``, the process environment by
    default), each profile loads as its NVIDIA variant (model_option.py); a
    value it does not know raises.
    """
    import os

    from .model_option import nvidia_stages, nvidia_variant

    stages = nvidia_stages(os.environ if environ is None else environ)
    bindings = dict(bindings or {})
    content = json.loads(PUBLISHED_PROFILES.read_text())
    if "intake-e2e" in bindings.values():
        content["nodes"].append(
            dict(id="intake-e2e", parent_id="insects", name="Intake test collection")
        )
    registry = CollectionProfileRegistry.model_validate(
        dict(content, bindings=bindings)
    )
    return nvidia_variant(registry, stages)
