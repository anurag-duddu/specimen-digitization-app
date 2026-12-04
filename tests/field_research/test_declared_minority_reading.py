"""On a declared run, one reader's spelling that the image's judgement repeats does not settle
over the spelling two or more readers wrote at the same place (agreement._settle_by_rule,
`outvoted`).

economic-geology/img-2276 of the collections run (paid-upright-econgeo-1) settled its
acquisition as "Purchase from: H.H. Nininge", the first reader's text, where the two other
readers wrote "Nininger": the first pass answered the first reader's letter at that unit, and a
candidate the image names ranked above one only readers agree on, whatever their number. The
owner, 2026-12-04: "Nininger should have been fixed by harness". Insect runs rank as before."""

import pytest
from test_declared_catalogue_holds import HERPS3, KEY, LIZARD, LIZARD_ANSWERS, LIZARD_MISREAD, finished, lizard

from specimen_digitization.application.domain import Disposition, FieldValue, ValueState
from specimen_digitization.application.reading_units import UNCERTAIN, ReadingUnit, ReadingUnits, UnitText
from specimen_digitization.field_research import agreement
from specimen_digitization.field_research import step as field_step
from specimen_digitization.field_research.contracts import Candidate, FieldTask, Reading

USES_SECOND_OPINION = True


def label_of(rows, images):
    """One label's readers ("a", "b", "c": as many as a row gives texts) and its units by hand:
    `rows` gives each unit's line and each reader's text there ("" where a reader wrote nothing);
    `images` each unit's image, a reader's key, whose text it names, or a judgement."""
    keys = "abc"[:len(rows[0]) - 1]
    texts, units, previous = dict.fromkeys(keys, ""), [], None
    for number, ((line, *written), image) in enumerate(zip(rows, images), 1):
        readers = {}
        for key, text in zip(keys, written):
            if texts[key] and text:
                texts[key] += " " if line == previous else "\n"
            readers[key] = UnitText(text=text, start=len(texts[key]), end=len(texts[key]) + len(text))
            texts[key] += text
        units.append(ReadingUnit(id=f"L:{number}", label="L", lines=(line, line), readers=readers,
            image=readers[image].text if image in readers else image))
        previous = line
    built = ReadingUnits(label="L", units=units)
    return {key: Reading(f"1{key.upper()}", "L", key, "raw_reading", text, units=built) for key, text in texts.items()}


def settled(key, readings, texts, *, declared):
    """The label as the rule settles it, each reader's candidate being its own text of `texts`."""
    task = FieldTask(key, False, FieldValue(), tuple(Candidate(reading.name, text, text, f"e{reading.name}")
        for reading, text in zip(readings.values(), texts) if text), (), declared=declared)
    return agreement.labels(task, tuple(readings.values()), [])["L"]


SHORT, WHOLE = "Purchase from: H.H. Nininge", "Purchase from: H.H. Nininger"
NININGER = [(1, "Purchase from: H.H.", "Purchase from: H.H.", "Purchase from: H.H."), (1, "Nininge", "Nininger", "Nininger")]


def test_two_readers_spelling_settles_over_one_reader_s_that_the_image_repeats():
    """The label settles on what two of three readers wrote, marked, with the other text listed;
    on an insect run it settles, as before, on the one reader's text the image names."""
    readings = label_of(NININGER, ["a", "a"])
    declared = settled("acquisition", readings, [SHORT, WHOLE, WHOLE], declared=True)
    assert (declared.settled, declared.cleared, declared.why, declared.others) == (
        frozenset({WHOLE}), False, agreement.CONTESTED, (SHORT,))
    assert declared.basis == agreement.BY_AGREEMENT
    insect = settled("collectors", readings, [SHORT, WHOLE, WHOLE], declared=False)
    assert (insect.settled, insect.cleared, insect.why, insect.others) == (
        frozenset({SHORT}), False, agreement.CONTESTED, (WHOLE,))
    assert declared.candidates == insect.candidates  # the backings are the same; only the order changed


def test_the_expert_s_answer_of_the_two_readers_text_is_accepted_and_the_one_reader_s_refused():
    """What kept the harness from fixing it: the expert's check refused the two readers' text."""
    readings = tuple(label_of(NININGER, ["a", "a"]).values())
    task = FieldTask("acquisition", False, FieldValue(), tuple(Candidate(reading.name, text, text, f"e{reading.name}")
        for reading, text in zip(readings, [SHORT, WHOLE, WHOLE])), (), declared=True)
    found = agreement.labels(task, readings, [])

    def refused(literal):
        return agreement._disagreement_by_rule(task, readings, found, literal=literal, authority_id=None, cited=(),
            answers=[], sources=frozenset())

    assert refused(WHOLE) is None
    assert refused(SHORT).reason == agreement.DIFFER and repr(WHOLE) in refused(SHORT).retry


@pytest.mark.parametrize(("rows", "images", "texts", "first"), [
    pytest.param([(1, "H.H.", "H.H."), (1, "Nininge", "Nininger")], ["a", "a"], ["H.H. Nininge", "H.H. Nininger"],
        "H.H. Nininge", id="one-reader-each"),
    pytest.param([(1, "H.H.", "H.H.", "H.H."), (1, "Nininge", "Nininger", "Niniger")], ["a", "a"],
        ["H.H. Nininge", "H.H. Nininger", "H.H. Niniger"], "H.H. Nininge", id="three-readers-three-spellings"),
    pytest.param([(1, "H.H.", "H.H.", "H.H."), (1, "Nininge", "Nininger", "Nininger")], ["b", "b"],
        ["H.H. Nininge", "H.H. Nininger", "H.H. Nininger"], "H.H. Nininger", id="the-image-names-the-two-readers-text"),
])
def test_what_the_image_names_still_settles_where_no_two_readers_outnumber_it(rows, images, texts, first):
    """One reader each, three spellings, or the image naming the two readers' own text: the
    candidate the image names settles, as on main."""
    label = settled("acquisition", label_of(rows, images), texts, declared=True)
    assert label.settled == frozenset({first}) and label.basis == agreement.BY_IMAGE


def test_two_readers_text_at_another_place_does_not_outvote_what_the_image_names():
    """fossil-inverts/p1034's shape with the image uncertain at the second line: a text two
    readers wrote on another line is no second spelling of the line the image names."""
    rows = [(1, "Fossil Star=Fish", "Fossil Star-Fish"), (2, "Ophioderma decheni Ag.", "Ophioderma decheni Ag.")]
    readings = label_of(rows, ["a", UNCERTAIN])
    task = FieldTask("name", True, FieldValue(), (Candidate("1A", "Fossil Star=Fish", "Fossil Star=Fish", "ea"),
        Candidate("1B", "Fossil Star-Fish", "Fossil Star-Fish", "eb"),
        Candidate("1A", "Ophioderma decheni Ag.", "Ophioderma decheni Ag.", "ec"),
        Candidate("1B", "Ophioderma decheni Ag.", "Ophioderma decheni Ag.", "ed")), (), declared=True)
    label = agreement.labels(task, tuple(readings.values()), [])["L"]
    assert (label.settled, label.why, label.others) == (
        frozenset({"Fossil Star=Fish"}), agreement.CONTESTED, ("Ophioderma decheni Ag.",))


def test_a_text_inside_the_one_the_image_names_does_not_outvote_it():
    """economic-geology/img-2258 upright: every reader wrote "Bituminous Shale," and one wrote on
    past it, with the image naming that reader's text. The short text covers fewer units: it is
    no other spelling of the longer one, which settles as before."""
    rows = [(1, "Bituminous Shale,", "Bituminous Shale,", "Bituminous Shale,"),
        (1, "“Pyrolusite”", "'Pyrolusite'", "'Pyrolusite'")]
    short, whole = "Bituminous Shale,", "Bituminous Shale, “Pyrolusite”"
    readings = label_of(rows, ["a", "a"])
    task = FieldTask("description", False, FieldValue(), (*(Candidate(reading.name, short, short, f"e{reading.name}")
        for reading in readings.values()), Candidate("1A", whole, whole, "ew")), (), declared=True)
    label = agreement.labels(task, tuple(readings.values()), [])["L"]
    assert (label.settled, label.why, label.others) == (frozenset({whole}), agreement.CONTESTED, (short,))


# The run --------------------------------------------------------------------------------------

def first(units):
    """A label's units whose image names the first reader's text at every unit."""
    return units.model_copy(update={"units": [
        unit.model_copy(update={"image": text}) if (text := list(unit.readers.values())[0].text) else unit
        for unit in units.units]})


def test_a_name_two_of_three_readers_wrote_settles_over_the_first_reader_s_misspelling(tmp_path, monkeypatch):
    """herps/img-0495's label with the first pass naming the first reader's text everywhere. The
    expert answers the name two readers wrote and the step keeps it; the label's settlement is
    marked for the other spelling, and that mark on the mandatory name holds the record."""
    rig = lizard(tmp_path, monkeypatch, image=first)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS3, LIZARD_ANSWERS, {"name": LIZARD})
    value = run.fields["name"]
    assert (value.state, value.literal) == (ValueState.SUPPORTED, LIZARD)
    assert LIZARD_MISREAD not in (value.literal, value.parsed)
    codes = [item.reason_code for item in run.findings if item.rule_id == field_step.SETTLEMENT and item.field_key == "name"]
    assert codes == [field_step.marked_code("name", region, agreement.CONTESTED)]
    assert run.disposition == Disposition.REVIEW and f"marked:name:{region}:{agreement.CONTESTED}" in run.reasons
    assert (run.fields[KEY].state, run.fields[KEY].parsed) == (ValueState.SUPPORTED, "251836")
