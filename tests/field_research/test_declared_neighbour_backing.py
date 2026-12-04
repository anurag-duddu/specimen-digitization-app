"""A declared profile's value that every reader of the label wrote alike keeps the image's
backing when a unit beside it differs between the readers (agreement.image_backs).

The owner's ruling of 2026-12-04, on the condition that held 40 photos of the collections
run whose number and name every reader wrote and the image named: "Yeah I mean the whole
harness is there to catch and fix right. It can relax. We're relying on the harness for
final not on first readings alone". Insect runs keep the condition as it was
(test_handled_before_marked's review inputs)."""

import pytest
from test_declared_catalogue_holds import HERPS3, KEY, LIZARD, THREE, finished, most
from test_handled_before_marked import label_of
from test_step import build_rig, resolved

from specimen_digitization.application.domain import Disposition, FieldValue, ValueState
from specimen_digitization.field_research import agreement, second_opinion
from specimen_digitization.field_research import step as field_step
from specimen_digitization.field_research.contracts import Candidate, FieldTask

USES_SECOND_OPINION = True

MINERALS3 = THREE["geology_economic_geology_meteorites_labels"]
SHALE = "Hydrocarbons- Oil Shale"
# economic-geology/img-2235 upright (paid-upright-econgeo-1): two readers kept the count on a
# line of its own between the number and the name, the third left it out.
CARD = f"Field Museum\nDepartment of Geology\nCat. No. E 16449\nNo. of Spp. 5\nName: {SHALE}\nLoc.: Debec, Colorado"
COUNT = "No. of Spp. 5\n"


def card(tmp_path, monkeypatch, first, rest=CARD, *, profile=MINERALS3, number="Cat. No. E 16449", name=SHALE,
        quote=f"Name: {SHALE}"):
    """One label read by three readers: the first writes `first`, the others `rest`; the first
    pass names on the image what most readers wrote at each unit."""
    import test_step

    monkeypatch.setattr(test_step, "seen_units", most)
    candidates = [*[(KEY, reading, number, number) for reading in ("1A", "1B", "1C")],
        *[("name", reading, name, quote) for reading in ("1A", "1B", "1C")]]
    return build_rig(tmp_path, first, rest, candidates=candidates, profile=profile)


def settlements(run, region):
    return {item.field_key: item.reason_code for item in run.findings if item.rule_id == field_step.SETTLEMENT}


# The rule -------------------------------------------------------------------------------------

# Each unit's line and both readers' text there; the image names the first reader's text.
BESIDE = [
    pytest.param("name", [(1, "Danaus", "Danaus"), (1, "plexippus", "plexippus"), (2, "megalippe", "")],
        "Danaus plexippus", id="a-line-one-reader-left-out"),
    pytest.param("name", [(1, "Field Museum", "Department of Geology"), (2, "Oil Shale", "Oil Shale")],
        "Oil Shale", id="a-line-the-readers-wrote-differently"),
    pytest.param("name", [(1, "Oil Shale", "Oil Shale"), (2, "Loc.: Debec", "Loc.: Debeque")],
        "Oil Shale", id="another-field-s-line-below"),
]


def task_for(key, literal, *, declared):
    return FieldTask(key, True, FieldValue(), tuple(Candidate(name, literal, literal, f"e{name}")
        for name in ("1A", "1B")), (), declared=declared)


@pytest.mark.parametrize(("key", "rows", "literal"), BESIDE)
def test_a_text_every_reader_wrote_alike_is_backed_by_the_image_at_its_own_units(key, rows, literal):
    """On a declared run the label settles the text cleared, on the image; the same readings
    on an insect run settle it marked, as before."""
    readings = label_of(rows, ["a"] * len(rows))
    group = tuple(readings.values())
    assert agreement.written_alike(group, literal) and not agreement.image_names(readings["a"], literal)
    declared = agreement.labels(task_for(key, literal, declared=True), group, [])["L"]
    assert (declared.settled, declared.cleared, declared.why) == (frozenset({literal}), True, None)
    assert declared.basis == agreement.BY_IMAGE
    insect = agreement.labels(task_for(key, literal, declared=False), group, [])["L"]
    assert (insect.settled, insect.cleared, insect.why) == (frozenset({literal}), False, agreement.TEXT_ONLY)


@pytest.mark.parametrize(("rows", "images", "literal"), [
    pytest.param([(1, "Oil Shale", "Oil Shales"), (2, "Loc.: Debec", "Loc.: Debeque")], ["a", "a"], "Oil Shale",
        id="one-reader-wrote-the-value-otherwise"),
    pytest.param([(1, "Oil Shale", "Oil Shale"), (2, "Loc.: Debec", "Loc.: Debeque")], ["uncertain", "a"], "Oil Shale",
        id="the-image-is-uncertain-at-the-value"),
])
def test_the_units_beside_a_text_are_read_as_before_unless_every_reader_wrote_it_and_the_image_names_it(
        rows, images, literal):
    """A text one reader writes otherwise keeps the whole condition (the unit beside it differs
    and is on the image: no backing); and a text the image is uncertain at is not named by it,
    whatever stands beside it."""
    from specimen_digitization.application.reading_units import UNCERTAIN

    readings = label_of(rows, [UNCERTAIN if image == "uncertain" else image for image in images])
    group = tuple(readings.values())
    label = agreement.labels(task_for("name", literal, declared=True), group, [])["L"]
    assert not label.cleared and agreement.IMAGE not in {kind for c in label.candidates if literal in c.texts
        for kind in c.backings}


def test_a_text_one_reader_s_candidate_runs_past_keeps_the_units_beside_it():
    """economic-geology/img-2258 upright: every reader wrote "Bituminous Shale," and one reader's
    candidate runs on over the word after it, which the readers wrote differently and the image
    names. The label itself offers the longer value: the short text has no image backing, and
    the label settles as it does on an insect run, on the longer text, marked."""
    rows = [(1, "Bituminous Shale,", "Bituminous Shale,"), (1, "\u201cPyrolusite\u201d", "'Pyrolusite'")]
    short, whole = "Bituminous Shale,", "Bituminous Shale, \u201cPyrolusite\u201d"
    readings = label_of(rows, ["a", "a"])
    group = tuple(readings.values())
    assert agreement.written_alike(group, short)
    found = {}
    for declared in (True, False):
        task = FieldTask("description", False, FieldValue(), (Candidate("1A", short, short, "ea"),
            Candidate("1B", short, short, "eb"), Candidate("1A", whole, whole, "ew")), (), declared=declared)
        label = found[declared] = agreement.labels(task, group, [])["L"]
        assert (label.settled, label.cleared, label.why, label.others) == (
            frozenset({whole}), False, agreement.CONTESTED, (short,))
    assert found[True].candidates == found[False].candidates


# The run --------------------------------------------------------------------------------------

def test_a_line_one_reader_left_out_beside_the_number_and_the_name_does_not_hold_the_record(tmp_path, monkeypatch):
    """All three readers wrote the number and the name alike and the image names both; one
    reader left out the count's line between them. The label settles both cleared, the
    readers' doubt does not reach them, and the record clears."""
    rig = card(tmp_path, monkeypatch, CARD.replace(COUNT, "").replace("Debec", "Debeque"))
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, MINERALS3, {KEY: resolved("E 16449", reading="1B"), "name": resolved(SHALE, reading="1B")},
        {"name": SHALE})
    assert (run.fields[KEY].state, run.fields[KEY].parsed) == (ValueState.SUPPORTED, "E 16449")
    assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.SUPPORTED, SHALE)
    found = settlements(run, region)
    assert found[KEY] == field_step.cleared_code(KEY, region)
    assert found["name"] == field_step.cleared_code("name", region)
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt]) == {KEY, "name"}
    assert (run.disposition, run.reasons) == (Disposition.CLEARED, [])


# A name that runs on to the next line -----------------------------------------------------------
# What answers for a name settled short of a line below it is the second opinion, which fills the
# record on its own: paleobotany/img-9457 of the collections run (paid-full-profiles-1b) settled
# "ELATOCLADUS C.F. TENERRIMA" where every reader wrote "TENERRIMUS (Feistm.) Sahni" on the next
# line, and was held by the second opinion's "ELATOCLADUS C.F. TENERRIMA (Feistm.) Sahni".

SKINK = f"Field Museum of Natural History\nNo. 251836\n{LIZARD}\njonesi\nLocality Tanzania"
SKINK_ANSWERS = {KEY: resolved("251836", reading="1B"), "name": resolved(LIZARD, reading="1B")}


def skink(tmp_path, monkeypatch, first, **candidate):
    return card(tmp_path, monkeypatch, first, SKINK, profile=HERPS3, number="No. 251836",
        **({"name": LIZARD, "quote": LIZARD} | candidate))


@pytest.mark.parametrize("seen", [f"{LIZARD} jonesi", None], ids=["reads-the-whole-name", "reads-no-name"])
@pytest.mark.parametrize("first", [SKINK, SKINK.replace("jonesi\n", "")],
    ids=["every-reader-wrote-the-line", "one-left-it-out"])
def test_a_name_settled_short_of_the_line_below_is_held_by_the_second_opinion(tmp_path, monkeypatch, first, seen):
    """The label settles the name every reader wrote, cleared on the image, whether or not a
    reader left out the line below; the second opinion reads the name otherwise, or not at
    all, and that mark alone holds the record."""
    rig = skink(tmp_path, monkeypatch, first)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS3, SKINK_ANSWERS, {"name": seen})
    assert settlements(run, region)["name"] == field_step.cleared_code("name", region)
    assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.SUPPORTED, LIZARD)
    assert (run.disposition, run.reasons) == (Disposition.REVIEW, [f"marked:name:{region}:{second_opinion.DIFFERS}"])


def test_a_reader_s_absence_from_the_line_below_gives_what_every_reader_writing_it_gives(tmp_path, monkeypatch):
    """What the rule leaves open, as it was for a label its readers wrote alike: when the second
    opinion reads the short name too, the record clears on it."""
    for folder, first in (("alike", SKINK), ("left-out", SKINK.replace("jonesi\n", ""))):
        (tmp_path / folder).mkdir()
        rig = skink(tmp_path / folder, monkeypatch, first)
        run = finished(rig, HERPS3, SKINK_ANSWERS, {"name": LIZARD})
        assert (run.disposition, run.reasons, run.fields["name"].literal) == (Disposition.CLEARED, [], LIZARD), folder


# What stands beside the number ---------------------------------------------------------------

NUMBERED = f"Field Museum of Natural History\nNo. 251836{{}}\n{LIZARD}\nLocality Tanzania"


@pytest.mark.parametrize("beside", ["A", "/2", "-7"])
@pytest.mark.parametrize("alike", [True, False], ids=["every-reader-wrote-it", "one-left-it-out"])
def test_a_number_joined_to_more_of_an_identifier_does_not_settle_whoever_wrote_the_rest(
        tmp_path, monkeypatch, beside, alike):
    """The number's own guard is the place check of every reading's line (checks.catalogue_refusal),
    which the image's backing never stood in for: "251836A" is not the number 251836."""
    whole = NUMBERED.format(beside)
    rig = card(tmp_path, monkeypatch, whole if alike else NUMBERED.format(""), whole, profile=HERPS3,
        number="No. 251836", name=LIZARD, quote=LIZARD)
    run = finished(rig, HERPS3, SKINK_ANSWERS, {"name": LIZARD})
    assert (run.fields[KEY].state, run.disposition) == (ValueState.UNRESOLVED, Disposition.REVIEW)
    assert {f"mandatory_unresolved:{KEY}", f"identifier_format:{KEY}"} <= set(run.reasons)


def test_a_word_after_the_number_one_reader_left_out_gives_what_every_reader_writing_it_gives(tmp_path, monkeypatch):
    """A word the place check reads as no part of the number ("No. 251836 A") never kept the
    number from clearing where every reader wrote it; it no longer does where one left it out."""
    whole = NUMBERED.format(" A")
    for folder, first in (("alike", whole), ("left-out", NUMBERED.format(""))):
        (tmp_path / folder).mkdir()
        rig = card(tmp_path / folder, monkeypatch, first, whole, profile=HERPS3, number="No. 251836", name=LIZARD,
            quote=LIZARD)
        (region,) = (item.id for item in rig.specimen.run.regions)
        run = finished(rig, HERPS3, SKINK_ANSWERS, {"name": LIZARD})
        assert settlements(run, region)[KEY] == field_step.cleared_code(KEY, region), folder
        assert (run.fields[KEY].parsed, run.disposition, run.reasons) == ("251836", Disposition.CLEARED, []), folder
