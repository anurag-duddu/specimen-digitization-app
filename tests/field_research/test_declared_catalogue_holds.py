"""What the paid sample of 2026-12-03 showed on the nine new collections, under their own profiles.

Measured on 27 label photos (head 73b476b0): no record cleared, and two of the reasons were not
the label's. A catalogue number handed over with its printed heading or the museum's name around
it ("No. 251836", "FIELD MUSEUM 394548 NATURAL HISTORY") could not settle, because the expert may
not cut a candidate; and one number written with and without a space on two labels ("P 10018",
"P10018") was answered as two possibilities. Both settle now, on the same evidence as before.

The same sample's baseline on main cleared two of these records wrongly, bound as insect slides:
a bird whose name was filed as a habitat, and a shell lot with no name at all. Under their own
profiles the name is a field of its own, and a record whose name did not settle waits for a person.
"""

import pytest
from test_declared_profile_experts import answer
from test_declared_profile_experts import run as ask
from test_declared_profile_step import LACKS, script_for, two_labels
from test_experts import Script, call, retries
from test_first_pass_advice import with_units
from test_second_opinion import Opinion
from test_step import build_rig, mounted, resolved, settle

from specimen_digitization.application import first_pass, harness
from specimen_digitization.application.collection_profiles import (
    preview_registry,
    published_registry,
)
from specimen_digitization.application.domain import Disposition, ValueState
from specimen_digitization.field_research import contracts, second_opinion
from specimen_digitization.field_research import step as field_step
from specimen_digitization.field_research.contracts import FieldAnswer, Reading

USES_SECOND_OPINION = True

PUBLISHED = published_registry(environ={})
DECLARED = {profile.id: profile for profile in preview_registry(PUBLISHED).profiles if profile.declares_fields}
BIRDS = DECLARED["zoology_birds_labels"]
HERPS = DECLARED["zoology_amphibians_reptiles_labels"]
SHELLS = DECLARED["zoology_invertebrates_labels"]
FOSSILS = DECLARED["geology_fossil_invertebrates_labels"]
MINERALS = DECLARED["geology_economic_geology_meteorites_labels"]
KEY = "catalogue_number"
OWL = "AEGOLIUS ACADICUS"
OWL_LINE = "FIELD MUSEUM 394548 NATURAL HISTORY"


def headings(profile):
    return profile.field_spec(KEY).headings


def filed(**literals):
    """Organiser candidates of both readers of the first label, each quoted as written."""
    return [(key, reading, literal, literal) for key, literal in literals.items() for reading in ("1A", "1B")]


def headed(profile, tmp_path, **literals):
    """A rig whose one label writes each field as "key: literal", the form two_labels quotes."""
    text = "\n".join(f"{key}: {literal}" for key, literal in literals.items())
    candidates = [(key, reading, literal, f"{key}: {literal}")
        for key, literal in literals.items() for reading in ("1A", "1B")]
    return build_rig(tmp_path, text, candidates=candidates, profile=profile)


def four(first, second):
    """Two labels, each read alike by two readers."""
    return with_units(tuple(Reading(f"{label}{letter}", f"region-{label}", f"obs-{label}{letter}", "raw_reading", text)
        for label, text in ((1, first), (2, second)) for letter in "AB"))


def offered(first, second):
    return tuple((f"{label}{letter}", text) for label, text in ((1, first), (2, second)) for letter in "AB")


def finished(rig, profile, answers, seen):
    """The run through the workflow's own steps to its end, with a second opinion that sees
    `seen` for each field (None: it sees none)."""
    mounted(rig, script_for(rig, **answers))
    opinion = Opinion({spec.key: {"value": seen.get(spec.key), "evidence": "L1"}
        for spec in profile.fields if spec.kind != "identifier"})
    rig.workflow.second_opinion = second_opinion.SecondOpinionStep(model_factory=opinion.factory)
    saved = rig.workflow.step(rig.principal, rig.specimen.id)
    while saved.run.stage not in {"finalized", "processing_blocked", "retry_scheduled"}:
        saved = rig.workflow.step(rig.principal, rig.specimen.id)
    assert (saved.run.stage, saved.run.blocker) == ("finalized", None)
    return saved.run


# A number handed over with its heading or the museum's name -------------------------------


@pytest.mark.parametrize(("profile", "literal", "number"), [
    (BIRDS, OWL_LINE, "394548"),
    (BIRDS, "Field Museum of Natural History\nNo. 394548", "394548"),
    (HERPS, "No. 251836", "251836"),
    (HERPS, "Cat. No.: 251836.", "251836"),
    (FOSSILS, "No. P 10018", "P 10018"),
    (FOSSILS, "Pal. Col. No. P10018", "P10018"),
    (FOSSILS, "Catalog #: (PE 91234)", "PE 91234"),
    (FOSSILS, "No. 56649 UC", "56649 UC"),
])
def test_a_number_inside_only_its_heading_or_the_museums_name_is_the_number_alone(profile, literal, number):
    rule = profile.catalogue_number
    assert rule.read(literal) is None and rule.read(number) is not None
    assert rule.alone(literal, headings(profile)) == number
    assert number in literal


@pytest.mark.parametrize(("profile", "literal"), [
    (BIRDS, "394548"),  # already the number: nothing to cut
    (BIRDS, "FMNH 394548"),
    (BIRDS, "Field No. 12345"),
    (BIRDS, "Orig. No. 12345"),
    (BIRDS, "Coll. No. 12345"),
    (BIRDS, "No. of specimens 12345"),
    (BIRDS, "No. 12345 67890"),  # two numbers
    (BIRDS, "No. 12345 1923"),  # a number and other digits
    (BIRDS, "No. 12345 Chicago"),
    (BIRDS, "Museum Field No. 12345"),
    (HERPS, "Acc. No. 251836"),
    (HERPS, "Loan No. 251836"),
    (FOSSILS, "No. 10018"),  # no number of the rule's form: the series is missing
    (FOSSILS, "Catalog #: P 1035 G-10588"),
    (FOSSILS, "Loc. No. P 10018"),
])
def test_what_stands_beside_a_number_is_never_cut_away(profile, literal):
    assert profile.catalogue_number.alone(literal, headings(profile)) is None


def test_the_expert_and_the_cut_find_the_same_numbers_in_a_line():
    rule = FOSSILS.catalogue_number
    assert rule.numbers("No. (PE 12345), also 5555 UC and P23456.") == [
        (5, 13, "PE 12345"), (21, 28, "UC 5555"), (33, 39, "P 23456")]
    assert rule.numbers("PE12345PE23456") == [] and rule.numbers("PE 12345678") == []
    # A number inside a longer one is not a number of its own.
    assert BIRDS.catalogue_number.numbers("FMNH 394548") == [(0, 11, "394548")]


def test_a_bird_label_as_main_cleared_it_wrongly_settles_its_number_and_its_name(tmp_path):
    """birds/img-0471: the number stands inside the museum's printed name and the bird's name on
    the next line. Bound as an insect slide the name was filed as a habitat. Here the candidate
    enters as the number, the name is the name, and a candidate for a field the profile does not
    have is not stored."""
    candidates = [*filed(**{KEY: OWL_LINE, "name": OWL}), *filed(habitat=OWL)]
    rig = build_rig(tmp_path, f"{OWL_LINE}\n{OWL}", candidates=candidates, profile=BIRDS)
    run = rig.specimen.run
    assert "habitat" not in run.fields and "taxon" not in run.fields
    rows = sorted(row.locator.partition("#")[2] for row in run.evidence if row.kind == "literal")
    # Each reader: the number's six digits inside the quoted line, and the name.
    assert rows == ["quote=0-35;literal=13-19"] * 2 + ["quote=36-53;literal=36-53"] * 2

    run = finished(rig, BIRDS, {KEY: resolved("394548"), "name": resolved(OWL)}, {"name": OWL})
    number, name = run.fields[KEY], run.fields["name"]
    assert (number.state, number.literal, number.parsed) == (ValueState.SUPPORTED, "394548", "394548")
    assert (name.state, name.literal) == (ValueState.SUPPORTED, OWL)
    assert (run.disposition, run.reasons) == (Disposition.CLEARED, [])


def test_a_field_number_handed_over_as_the_catalogue_number_is_not_cut_out_and_holds(tmp_path):
    line = "Field No. 12345"
    rig = build_rig(tmp_path, f"{line}\n{OWL}", candidates=filed(**{KEY: line, "name": OWL}), profile=BIRDS)
    rows = [row.locator.partition("#")[2] for row in rig.specimen.run.evidence
        if row.kind == "literal" and row.excerpt == line]
    assert rows == ["quote=0-15;literal=0-15"] * 2
    settle(rig, script_for(rig, **{KEY: resolved("12345"), "name": resolved(OWL)}))
    run = rig.specimen.run
    assert run.fields[KEY].state != ValueState.SUPPORTED and not run.fields[KEY].parsed
    assert run.disposition == Disposition.REVIEW and f"mandatory_unresolved:{KEY}" in run.reasons


def test_an_insect_run_stores_its_candidates_as_they_were_handed_over(tmp_path):
    line = "No. 251836"
    rig = build_rig(tmp_path, f"{line}\nChicago", candidates=[("fmnh_ins_number", name, line, line) for name in ("1A", "1B")])
    run = rig.specimen.run
    assert harness._catalogue_rule(run) == (None, ())
    assert [row.locator.partition("#")[2] for row in run.evidence if row.kind == "literal"] == [
        "quote=0-10;literal=0-10"] * 2


# One number written with and without a space ------------------------------------------------


def test_one_number_spaced_two_ways_is_sent_back_to_be_resolved():
    """fossil-inverts/p10018-label: label 1 writes "P 10018", label 2 "P10018"."""
    script = Script(
        call("check_catalog_number", literal="P 10018"),
        {"outcome": "several_possibilities", "options": ["P 10018", "P10018"],
         "explanation": "Label 1 writes P 10018; label 2 writes P10018."},
        answer("P 10018"))
    outcome = ask(script, FOSSILS, KEY, four("P 10018", "P10018"), offered("P 10018", "P10018"))
    [refusal] = retries(script.seen[2][0])
    assert "the same catalogue number, P 10018" in refusal and "one number, not several" in refusal
    assert (outcome.answer.outcome, outcome.answer.literal) == ("resolved", "P 10018")
    assert outcome.answer.reading_names == ["1A", "1B"] and len(script.seen) == 3


@pytest.mark.parametrize(("first", "second", "refused"), [
    ("P 10018", "P 10019", "two different accepted"),  # two numbers
    ("P 10018", "P. 10018", "labels write different text"),  # one number, two texts by more than spacing
    ("P 10018", "FMNH P 10018", "labels write different text"),
])
def test_a_resolved_number_is_refused_when_the_labels_differ_by_more_than_spacing(first, second, refused):
    script = Script(call("check_catalog_number", literal=first), answer(first),
        {"outcome": "several_possibilities", "options": [first, second], "explanation": "The labels differ."})
    outcome = ask(script, FOSSILS, KEY, four(first, second), offered(first, second))
    assert refused in retries(script.seen[2][0])[0]
    assert outcome.answer.outcome == "several_possibilities"


def test_a_label_whose_own_readers_differ_keeps_the_number_from_settling():
    texts = with_units((*four("P 10018", "P10018")[:3],
        Reading("2B", "region-2", "obs-2B", "raw_reading", "P10013")))
    pairs = (*offered("P 10018", "P10018")[:3], ("2B", "P10013"))
    script = Script(call("check_catalog_number", literal="P 10018"), answer("P 10018"),
        {"outcome": "sources_cannot_resolve", "explanation": "Label 2's readers differ."})
    outcome = ask(script, FOSSILS, KEY, texts, pairs)
    assert retries(script.seen[2][0]) and outcome.answer.outcome == "sources_cannot_resolve"


@pytest.mark.parametrize("options", [
    ["P 10018", "P 10019"],  # two numbers
    ["P 10018", "P. 10018"],  # one number, but two texts by more than spacing
    ["P 10018", "Loan G-10588"],  # one option is no number
])
def test_options_that_differ_by_more_than_spacing_stay_options(options):
    script = Script({"outcome": "several_possibilities", "options": options, "explanation": "The labels differ."})
    outcome = ask(script, FOSSILS, KEY, four(*options), offered(*options))
    assert outcome.answer.outcome == "several_possibilities" and len(script.seen) == 1


def test_one_number_spaced_two_ways_on_two_labels_settles(tmp_path):
    """Through the step, in memory (the rig's second label is not one the repository keeps): the
    number settles on the answer's literal, and neither label is marked for it. No second
    opinion ran here, so the name's mark is the only thing left."""
    rig = headed(FOSSILS, tmp_path, **{KEY: "P 10018", "name": "Trilobita"})
    two_labels(rig, KEY, "P 10018", "P10018")
    settle(rig, script_for(rig, **{KEY: resolved("P 10018"), "name": resolved("Trilobita")}))
    run = rig.specimen.run
    number = run.fields[KEY]
    assert len(run.regions) == 2
    assert (number.state, number.literal, number.parsed) == (ValueState.SUPPORTED, "P 10018", "P 10018")
    assert [code.rsplit(":", 1)[1] for code in run.reasons] == [second_opinion.NOT_CHECKED]
    assert not [code for code in (*run.reasons, *run.open_reasons) if KEY in code or "transcription" in code]


@pytest.mark.parametrize(("second", "code"), [("P 10019", f"catalogue_numbers_differ:{KEY}"),
    ("P. 10018", f"mandatory_unresolved:{KEY}"), ("FMNH P 10018", f"mandatory_unresolved:{KEY}")])
def test_labels_that_differ_by_more_than_spacing_still_hold(tmp_path, second, code):
    rig = headed(FOSSILS, tmp_path, **{KEY: "P 10018", "name": "Trilobita"})
    two_labels(rig, KEY, "P 10018", second)
    settle(rig, script_for(rig, **{KEY: resolved("P 10018"), "name": resolved("Trilobita")}))
    run = rig.specimen.run
    assert run.fields[KEY].state == ValueState.AMBIGUOUS and not run.fields[KEY].parsed
    assert {f"mandatory_unresolved:{KEY}", code} <= set(run.reasons) and run.disposition == Disposition.REVIEW


def test_a_second_number_the_organiser_did_not_offer_holds_at_the_step_too(tmp_path):
    """The step's own scan of the readings, not only the expert's: its scripted answer here
    never passed the expert's check."""
    text = f"{KEY}: P 10018\nname: Trilobita\nsee also P 20044"
    rig = build_rig(tmp_path, text, candidates=[(KEY, name, "P 10018", f"{KEY}: P 10018") for name in ("1A", "1B")],
        profile=FOSSILS)
    settle(rig, script_for(rig, **{KEY: resolved("P 10018")}))
    run = rig.specimen.run
    assert run.fields[KEY].state == ValueState.AMBIGUOUS and not run.fields[KEY].parsed
    assert {f"mandatory_unresolved:{KEY}", f"catalogue_numbers_differ:{KEY}"} <= set(run.reasons)


# A record whose name did not settle waits for a person ------------------------------------


@pytest.mark.parametrize("profile_id", sorted(DECLARED))
def test_every_new_profile_needs_its_number_and_its_name(profile_id):
    profile = DECLARED[profile_id]
    assert profile.mandatory_fields == (KEY, "name")
    assert not {KEY, "name"} & contracts.not_on_label(profile)


def test_a_lot_whose_labels_write_two_names_is_held_for_its_name(tmp_path):
    """invertebrates/167183: the number is the lot's, and two labels write two names. Bound as an
    insect slide it cleared with no name. Here the number settles and the name is a person's."""
    first, second = "Galeodea cassidariformis", "Cassidaria cassidariformis"
    rig = headed(SHELLS, tmp_path, **{KEY: "167183", "name": first})
    two_labels(rig, "name", first, second)
    options = FieldAnswer(outcome="several_possibilities", options=[first, second],
        explanation="Label 1 writes one name; label 2 writes another.")
    for answered in (options, resolved(first)):
        settle(rig, script_for(rig, **{KEY: resolved("167183"), "name": answered}))
        run = rig.specimen.run
        assert len(run.regions) == 2
        assert (run.fields[KEY].state, run.fields[KEY].parsed) == (ValueState.SUPPORTED, "167183")
        assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.AMBIGUOUS, None)
        assert run.disposition == Disposition.REVIEW and "mandatory_unresolved:name" in run.reasons


def test_a_label_with_a_number_and_no_name_is_held_for_its_name(tmp_path):
    rig = build_rig(tmp_path, "167183\nFlorida", candidates=filed(**{KEY: "167183"}), profile=SHELLS)
    run = finished(rig, SHELLS, {KEY: resolved("167183"), "name": LACKS}, {})
    assert run.fields[KEY].state == ValueState.SUPPORTED
    assert run.fields["name"].state != ValueState.SUPPORTED and not run.fields["name"].literal
    assert run.disposition == Disposition.REVIEW and "mandatory_unresolved:name" in run.reasons


@pytest.mark.parametrize(("profile", "literal"), [(BIRDS, "3945"), (SHELLS, "1671"), (FOSSILS, "10018"),
    (FOSSILS, "FMNH-INS 0000 123 456"), (BIRDS, "PE 12345")])
def test_a_number_of_another_collections_form_is_not_this_collections_number(profile, literal):
    from specimen_digitization.field_research import checks

    assert profile.catalogue_number.read(literal) is None
    result = checks.check_catalog_number(literal, reading_texts=[literal], rule=profile.catalogue_number)
    assert result.status.value == "no_match" and not result.values


# Readers that differ elsewhere on the label ------------------------------------------------

SHALE = "Hydrocarbons- Oil Shale"
SHALE_LABEL = f"Cat. No. E 16451\nName: {SHALE}\nLoc.: Debec, Colorado"
TWO_PLACES = FieldAnswer(outcome="several_possibilities", options=["Debec", "Debeque"],
    explanation="One reader writes Debec, the other Debeque.")


def shale(tmp_path, profile=MINERALS, number="Cat. No. E 16451", key=KEY):
    """economic-geology/img-2225 in the paid sample: one label, two readers that write the
    number and the name alike and the place differently."""
    candidates = [*[(key, reading, number, number) for reading in ("1A", "1B")],
        *[("name", reading, SHALE, f"Name: {SHALE}") for reading in ("1A", "1B")],
        ("city", "1A", "Debec", "Loc.: Debec, Colorado"), ("city", "1B", "Debeque", "Loc.: Debeque, Colorado")]
    text = SHALE_LABEL.replace("Cat. No. E 16451", number)
    return build_rig(tmp_path, text, text.replace("Debec", "Debeque"), candidates=candidates, profile=profile)


def test_readers_that_differ_elsewhere_on_the_label_do_not_hold_a_number_and_name_all_wrote(tmp_path):
    """In the sample this record's only hold was the label's: its number and name were settled
    and unmarked, its place was not, and a label's doubt held any record whose number is drawn
    from it. Slides have a QR code to lift that; these labels have none."""
    rig = shale(tmp_path)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, MINERALS, {KEY: resolved("E 16451"), "name": resolved(SHALE), "city": TWO_PLACES},
        {"name": SHALE})
    assert [(item.resolved, bool(item.text)) for item in run.transcripts] == [(False, False)]
    assert (run.fields[KEY].state, run.fields[KEY].parsed) == (ValueState.SUPPORTED, "E 16451")
    assert (run.fields["name"].state, run.fields["name"].literal) == (ValueState.SUPPORTED, SHALE)
    assert run.fields["city"].state == ValueState.AMBIGUOUS
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt]) == {KEY, "name"}
    assert (run.disposition, run.reasons) == (Disposition.CLEARED, [])
    # The doubt stays beside the record, with a flag on every field drawn from the label.
    assert doubt in run.open_reasons and "mandatory_unresolved:city" in run.open_reasons
    assert {f"label_unsettled:{key}" for key in (KEY, "name", "city")} <= set(run.open_reasons)


def test_a_label_doubt_still_holds_when_the_second_opinion_differs_on_the_name(tmp_path):
    rig = shale(tmp_path)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, MINERALS, {KEY: resolved("E 16451"), "name": resolved(SHALE), "city": TWO_PLACES},
        {"name": "Hydrocarbons- Coal"})
    assert run.disposition == Disposition.REVIEW
    assert {f"unresolved_transcription:{region}", f"marked:name:{region}:{second_opinion.DIFFERS}"} <= set(run.reasons)
    assert field_step.read_alike(run, region, run.reasons) == {KEY}


def weakened(run, region, change):
    """The cleared record of the test above with one thing taken away; what the label's doubt
    then does."""
    change(run, region)
    doubt = f"unresolved_transcription:{region}"
    reasons = [doubt, *(item for item in field_step.marked_reasons(run))]
    holds, open_ = field_step.split_reasons(run, reasons, mandatory=MINERALS.mandatory_fields)
    return field_step.read_alike(run, region, reasons), doubt in holds, doubt in open_


def no_cleared_finding(run, region):
    run.findings[:] = [item for item in run.findings if item.reason_code != field_step.cleared_code(KEY, region)]


def text_only_mark(run, region):
    for item in run.findings:
        if item.reason_code == field_step.cleared_code(KEY, region):
            item.reason_code, item.severity = field_step.marked_code(KEY, region, "text_only"), "warning"


def one_reader_wrote_another_number(run, region):
    value = run.fields[KEY]
    row = next(item for item in run.evidence if item.id in value.evidence_ids and item.kind == "literal")
    value.evidence_relations[row.id] = "contradicts"


def one_reader_has_no_row(run, region):
    value = run.fields[KEY]
    row = next(item for item in run.evidence if item.id in value.evidence_ids and item.kind == "literal")
    value.evidence_ids.remove(row.id)


def first_pass_given_up(run, region):
    # A label the run gave up on holds no first-pass decision (first_pass.given_up_regions).
    run.first_pass_decisions[:] = []
    first_pass.give_up(run, region, "model_rate_limited")


def one_route(run, region):
    for item in run.observations:
        item.route_id = run.observations[0].route_id


def one_model(run, region):
    for item in run.observations:
        item.model_id = run.observations[0].model_id


def not_settled(run, region):
    run.fields[KEY].state = ValueState.AMBIGUOUS


def not_raw_grounded(run, region):
    run.fields[KEY].verbatim_by_observation = {}


def finding_cites_another_label(run, region):
    for item in run.findings:
        if item.reason_code == field_step.cleared_code(KEY, region):
            item.reason_code = field_step.cleared_code(KEY, "another-label")


@pytest.mark.parametrize("change", [no_cleared_finding, text_only_mark, one_reader_wrote_another_number,
    one_reader_has_no_row, first_pass_given_up, one_route, one_model, not_settled, not_raw_grounded,
    finding_cites_another_label])
def test_the_label_doubt_reaches_a_number_the_label_did_not_settle_on_every_readers_text(change, tmp_path):
    rig = shale(tmp_path)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, MINERALS, {KEY: resolved("E 16451"), "name": resolved(SHALE), "city": TWO_PLACES},
        {"name": SHALE})
    assert weakened(run, region, lambda *_: None) == ({KEY, "name"}, False, True)
    alike, holds, open_ = weakened(run, region, change)
    assert KEY not in alike and (holds, open_) == (True, False)


def test_a_reason_of_its_own_on_the_number_keeps_the_label_doubt_holding(tmp_path):
    rig = shale(tmp_path)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, MINERALS, {KEY: resolved("E 16451"), "name": resolved(SHALE), "city": TWO_PLACES},
        {"name": SHALE})
    doubt = f"unresolved_transcription:{region}"
    for own in (f"identifier_format:{KEY}", f"unsupported_parsed:{KEY}", f"evidence_missing:{KEY}",
            f"catalogue_numbers_differ:{KEY}", f"marked:{KEY}:{region}:conflict"):
        assert field_step.read_alike(run, region, [doubt, own]) == {"name"}
        holds, _ = field_step.split_reasons(run, [doubt, own], mandatory=MINERALS.mandatory_fields)
        assert doubt in holds
    # The label's other doubts are not the readers' difference: they hold as before.
    for other in (f"independent_observations_missing:{region}", f"raw_provenance_missing:{region}"):
        holds, _ = field_step.split_reasons(run, [other], mandatory=MINERALS.mandatory_fields)
        assert holds == [other]


def test_an_insect_slide_without_its_code_is_still_held_by_its_labels_doubt(tmp_path):
    """The same label on an insect run: no rule of a declared profile applies to it."""
    number = "FMNH-INS 0010001"
    rig = shale(tmp_path, None, number, "fmnh_ins_number")
    (region,) = (item.id for item in rig.specimen.run.regions)
    settle(rig, script_for(rig, fmnh_ins_number=resolved(number)))
    run = rig.specimen.run
    assert field_step.declared_profile_of(run) is None
    assert run.fields["fmnh_ins_number"].state == ValueState.SUPPORTED
    assert field_step.cleared_code("fmnh_ins_number", region) in [item.reason_code for item in run.findings]
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt]) == frozenset()
    assert run.disposition == Disposition.REVIEW and doubt in run.reasons


# What the review of 980e1c42 found --------------------------------------------------------


@pytest.mark.parametrize(("line", "literal", "whole"), [
    ("394548", "394548", True),
    ("FMNH 394548", "394548", True),  # the museum's lead-in is not part of the number
    ("FIELD MUSEUM 394548 NATURAL HISTORY", "394548", True),
    ("No. 394548", "394548", True),
    ("NO. 394548", "394548", True),  # a printed heading of the field, in capitals
    ("394548 M", "394548", True),  # one letter after it: a sex, not a series
    ("39454899", "394548", False),  # digits from inside a longer run
    ("3945480", "394548", False),
    ("PE 394548", "394548", False),  # another series' letters
    ("P. 394548", "394548", False),
    ("USNM 394548", "394548", False),  # another institution's number
    ("USNM No. 394548", "394548", False),  # another institution's "No."
    ("F.M.N.H. 394548", "394548", True),  # the museum's name, as an acronym with full stops
    ("Cat. No.   394548", "394548", True),  # a plain word for a number, however far the number is set
    ("Illinois, 394548", "394548", True),  # a comma ends what is attached to the number
    # A word attached before the number that is not its own heading may say what else it is.
    ("Accession No. 394548", "394548", False),
    ("Acc. 394548", "394548", False),
    ("Loan: 394548", "394548", False),
    ("Aegolius acadicus 394548", "394548", False),
    # A number joined to more of an identifier is not that number.
    ("394548/1", "394548", False),
    ("394548-2", "394548", False),
    ("A-394548", "394548", False),
    # A number stands apart: a hyphen, a query or a letter of any script beside it is not plain.
    ("-394548-", "394548", False),
    ("394548?", "394548", False),
    ("394548\u03b1", "394548", False),
    ("394548 UC", "394548", False),
    ("Chicago 394548", "394548", False),  # one word of the museum's name is not its name
    ("Chicago Natural 394548 History Museum", "394548", True),  # the name around the number, as tags print it
    ("Field Museum No. 394548", "394548", True),
    ("Field Nr. 394548", "394548", False),  # "Field" alone is not "Field Museum"
    ("Museum No. 394548", "394548", False),  # nor is "Museum": it may be another museum's
])
def test_a_reading_writes_a_bare_number_whole_only_away_from_other_series(line, literal, whole):
    rule, heads = BIRDS.catalogue_number, headings(BIRDS)
    assert rule.writes(line, literal, heads) is whole
    assert rule.writes(f"Aegolius acadicus\n{line}\nIllinois", literal, heads) is whole


def test_a_prefixed_number_is_whole_with_or_without_the_museums_lead_in():
    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    assert rule.writes("FMNH P 10018", "P 10018", heads) and rule.writes("No. P 10018", "P 10018", heads)
    assert not rule.writes("P 100189", "P 10018", heads) and not rule.writes("XP 10018", "P 10018", heads)


@pytest.mark.parametrize(("first", "second", "quote", "code"), [
    # One reader wrote a longer run of digits; the organiser offers the same six from both.
    ("394548", "39454899", None, "catalogue_literal_not_whole"),
    ("394548", "3945480", None, "catalogue_numbers_differ"),  # seven digits are a number too
    # Both readers wrote another series before the digits.
    ("PE 394548", "PE 394548", None, "catalogue_literal_not_whole"),
    ("USNM 394548", "USNM 394548", None, "catalogue_literal_not_whole"),
    # The line says what kind of number it is.
    ("Field No. 394548", "Field No. 394548", None, "catalogue_other_number"),
    ("394548 uncataloged", "394548 uncataloged", None, "catalogue_uncatalogued"),
    # What the review of b4ec947a found: two lot parts, and an accession and a loan number.
    ("394548/1", "394548/2", None, "catalogue_literal_not_whole"),
    ("Accession No. 394548", "Accession No. 394548", None, "catalogue_other_number"),
    ("Loan 394548", "Loan 394548", None, "catalogue_literal_not_whole"),
    # What the review of ff6d2cbd found: a field number under another word for "number", a form
    # the rule does not name, and two identifiers that differ by a letter of another script.
    ("Field Nr. 394548", "Field Nr. 394548", None, "catalogue_other_number"),
    ("Field Num 394548", "Field Num 394548", None, "catalogue_other_number"),
    ("-394548-", "-394548-", None, "catalogue_literal_not_whole"),
    ("394548\u03b1", "394548\u03b2", None, "catalogue_literal_not_whole"),
])
def test_the_step_refuses_a_number_the_expert_would_refuse(first, second, quote, code, tmp_path):
    """The scripted answer never met the expert's check, as an answer the settlement rule makes
    from the expert's options never does: the step refuses it by the same function."""
    candidates = [(KEY, "1A", "394548", first), (KEY, "1B", "394548", second),
        *[("name", reading, OWL, OWL) for reading in ("1A", "1B")]]
    rig = build_rig(tmp_path, f"{first}\n{OWL}", f"{second}\n{OWL}", candidates=candidates, profile=BIRDS)
    assert len([row for row in rig.specimen.run.evidence if row.kind == "literal"]) == 4
    run = finished(rig, BIRDS, {KEY: resolved("394548"), "name": resolved(OWL)}, {"name": OWL})
    number = run.fields[KEY]
    assert number.state != ValueState.SUPPORTED and not number.parsed
    assert run.disposition == Disposition.REVIEW and f"mandatory_unresolved:{KEY}" in run.reasons
    from specimen_digitization.field_research import checks

    refusal = checks.catalogue_refusal(BIRDS.catalogue_number, "394548", [f"{first}\n{OWL}", f"{second}\n{OWL}"],
        headings(BIRDS))
    assert refusal is not None and refusal[0] == code


def test_the_expert_refuses_digits_one_reader_wrote_inside_a_longer_run():
    script = Script(call("check_catalog_number", literal="394548"), answer("394548"),
        {"outcome": "several_possibilities", "options": ["394548", "39454899"], "explanation": "Readers differ."})
    readings = with_units((Reading("1A", "region-1", "obs-1A", "raw_reading", "394548"),
        Reading("1B", "region-1", "obs-1B", "raw_reading", "39454899")))
    ask(script, BIRDS, KEY, readings, (("1A", "394548"), ("1B", "394548")))
    assert "whole catalogue number" in retries(script.seen[2][0])[0]


def test_a_field_number_the_rule_made_from_options_does_not_settle(tmp_path):
    """Both readers write "Field No. PE12345" and the organiser offers "PE12345". An expert may
    answer several_possibilities, which its resolved-answer check never sees; the settlement rule
    then resolves it. The step refuses what the expert would have."""
    line = "Field No. PE12345"
    rig = build_rig(tmp_path, f"{line}\nname: Trilobita",
        candidates=[(KEY, name, "PE12345", line) for name in ("1A", "1B")], profile=FOSSILS)
    options = FieldAnswer(outcome="several_possibilities", options=["PE12345", "12345"],
        explanation="The label writes PE12345; the digits alone are 12345.")
    for given in (options, resolved("PE12345")):
        settle(rig, script_for(rig, **{KEY: given}))
        run = rig.specimen.run
        assert run.fields[KEY].state != ValueState.SUPPORTED and not run.fields[KEY].parsed
        assert run.disposition == Disposition.REVIEW and f"mandatory_unresolved:{KEY}" in run.reasons


def test_the_cut_stores_the_number_it_verified_and_repairs_no_candidate(tmp_path):
    # The value the organiser's step settles is the cut literal, the text the row locates.
    rig = build_rig(tmp_path, f"{OWL_LINE}\n{OWL}", candidates=filed(**{KEY: OWL_LINE, "name": OWL}), profile=BIRDS)
    number = rig.specimen.run.fields[KEY]
    assert (number.state, number.literal) == (ValueState.SUPPORTED, "394548")
    # A literal that is not in its quote is not a candidate, whatever the cut would leave of it.
    rig = build_rig(tmp_path / "second", f"394548\n{OWL}",
        candidates=[(KEY, name, "No. 394548", "394548") for name in ("1A", "1B")], profile=BIRDS)
    run = rig.specimen.run
    assert [row for row in run.evidence if row.kind == "literal"] == []
    assert run.fields[KEY].state != ValueState.SUPPORTED and not run.fields[KEY].literal


def test_a_lookup_that_matches_a_name_does_not_stand_in_for_the_image(tmp_path):
    """A zoology name two readers agree on where the first pass's image judgement is uncertain is
    backed by the readers alone. GBIF matching it changes nothing: a source never settles a
    declared text field, so it never clears one, and the label's doubt still reaches it. The
    name is written as GBIF's parser reads one (a capital genus), so the answer is about it."""
    from test_declared_sources import found_answer

    from specimen_digitization.application.reading_units import UNCERTAIN
    from specimen_digitization.field_research.contracts import FieldOutcome

    owl = "Aegolius acadicus"
    text = f"394548\n{owl}\nIllinois"
    rig = build_rig(tmp_path, text, text.replace("Illinois", "Ilinois"),
        candidates=filed(**{KEY: "394548", "name": owl}), profile=BIRDS)
    run = rig.specimen.run
    (region,) = (item.id for item in run.regions)
    for label in run.reading_units:
        for unit in label.units:
            if owl.split()[0] in "".join(span.text for span in unit.readers.values()) or owl.split()[1] in "".join(
                    span.text for span in unit.readers.values()):
                unit.image = UNCERTAIN
    found = found_answer(rig.blobs, source="gbif", query=owl, name=owl, authority="gbif:2497878")

    class Replay:
        sources = ("gbif",)

        async def lookup(self, source_id, query, *, field_key):
            return found

    async def matched(task, readings, tools):
        received = await tools.lookup("gbif", owl, field_key="name")
        return FieldOutcome("name", resolved(owl, cited=[received.evidence.id]), evidence=[received.evidence])

    scripted = script_for(rig, **{KEY: resolved("394548")})
    scripted.scripts["name"] = matched
    settle(rig, scripted, tools=Replay())
    from specimen_digitization.field_research import agreement

    assert agreement.identities([found], owl, "name") == {"gbif:2497878"}  # the lookup did match
    codes = [item.reason_code for item in run.findings]
    assert field_step.marked_code("name", region, "text_only") in codes
    assert field_step.cleared_code("name", region) not in codes
    assert field_step.cleared_code(KEY, region) in codes
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt, *field_step.marked_reasons(run)]) == {KEY}
    assert run.disposition == Disposition.REVIEW and field_step.marked_code("name", region, "text_only") in run.reasons


# What the review of b4ec947a found ---------------------------------------------------------


def test_a_number_joined_to_more_of_an_identifier_is_not_listed_and_two_joined_numbers_both_are():
    birds, fossils = BIRDS.catalogue_number, FOSSILS.catalogue_number
    for line in ("183446/1", "183446-2", "A-183446", "FMNH-183446/1", "183446/183447/1", "PE 12345/1"):
        assert birds.numbers(line) == [], line
    assert fossils.numbers("PE 12345/2") == [] and fossils.numbers("A-PE 12345") == []
    # A mark with a space beside it, or at the line's edge, joins nothing.
    assert birds.numbers("183446 - Chicago") == [(0, 6, "183446")] and birds.numbers("183446-") == []
    assert birds.numbers("FMNH-183446") == [(0, 11, "183446")]
    # Two numbers joined to each other are two numbers: a pair, a range.
    assert [value for *_, value in birds.numbers("183446-183450")] == ["183446", "183450"]
    assert [value for *_, value in fossils.numbers("PE 12345/P23456")] == ["PE 12345", "P 23456"]
    assert birds.read("183446/1") is None and birds.alone("No. 183446/1", headings(BIRDS)) is None
    # A form the rule does not name ("-22066-", on one jar in the inventory) is no number, cut or not.
    herps, heads = HERPS.catalogue_number, headings(HERPS)
    for line in ("-22066-", "22066?", "22066\u03b1", "\u03b122066", "22066*"):
        assert herps.numbers(line) == [] and herps.alone(line, heads) is None, line
    assert herps.alone("No. 251836", heads) == "251836" and herps.alone("No. 251836 ?", heads) is None
    assert herps.alone("No. - 251836", heads) is None and herps.alone("No.: (251836).", heads) == "251836"


def test_a_reader_who_wrote_a_longer_name_did_not_write_the_name(tmp_path):
    """One reader writes "Oil Shale", the other "Oil Shales"; the organiser offers "Oil Shale"
    for both, quoting each reader's line, and the first pass names the first reader's text. The
    label settles the name on the image, and both readers' rows support the value, since each
    quote holds the text. The readers still differ on the name: the label's doubt reaches it."""
    from specimen_digitization.field_research import agreement

    candidates = [*[(KEY, reading, "Cat. No. E 16451", "Cat. No. E 16451") for reading in ("1A", "1B")],
        ("name", "1A", SHALE, f"Name: {SHALE}"), ("name", "1B", SHALE, f"Name: {SHALE}s"),
        ("city", "1A", "Debec", "Loc.: Debec, Colorado"), ("city", "1B", "Debeque", "Loc.: Debeque, Colorado")]
    other = SHALE_LABEL.replace("Debec", "Debeque").replace(f"Name: {SHALE}", f"Name: {SHALE}s")
    rig = build_rig(tmp_path, SHALE_LABEL, other, candidates=candidates, profile=MINERALS)
    run = rig.specimen.run
    (region,) = (item.id for item in run.regions)
    (unit,) = (unit for label in run.reading_units for unit in label.units
        if {span.text for span in unit.readers.values()} == {"Shale", "Shales"})
    unit.image = "Shale"
    settle(rig, script_for(rig, **{KEY: resolved("E 16451"), "name": resolved(SHALE), "city": TWO_PLACES}))
    name = run.fields["name"]
    # The shape the rows-only test accepted: settled on the image, every reader's row supporting.
    assert (name.state, name.literal) == (ValueState.SUPPORTED, SHALE)
    assert field_step.cleared_code("name", region) in [item.reason_code for item in run.findings]
    rows = [item for item in run.evidence if item.id in name.evidence_ids and item.kind == "literal"
        and name.evidence_relations.get(item.id) == "supports"]
    assert {i for row in rows for i in row.observation_ids} == {item.id for item in run.observations}
    readings = [item for item in field_step.run_readings(run) if item.region_id == region]
    assert not agreement.written_alike(readings, SHALE) and agreement.written_alike(readings, "E 16451")
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt]) == {KEY}
    holds, _ = field_step.split_reasons(run, [doubt], mandatory=MINERALS.mandatory_fields)
    assert doubt in holds


# One reader of three writes the name differently ---------------------------------------------
# The paid sample on 980e1c42 (paid-sample-profiles-2b, three readers): herps/img-0495 and
# vert-paleo/label had both mandatory fields settled and unmarked and one hold only, the
# label's doubt. In each, one reader of three misspelled the name ("Coradylus" beside two
# "Cordylus", "Protaspsis" beside two "Protaspis"), the first pass named the two readers'
# text on the image, and the expert and the second opinion settled it.

THREE = {profile.id: profile for profile in preview_registry(published_registry(
    environ={"SPECIMEN_NVIDIA_STAGES": "readers"})).profiles if profile.declares_fields}
HERPS3 = THREE["zoology_amphibians_reptiles_labels"]
BONES3 = THREE["geology_fossil_vertebrates_labels"]
LIZARD, LIZARD_MISREAD = "Cordylus tropidosternum", "Coradylus tropidosternum"
LIZARD_LABEL = f"Field Museum of Natural History\nNo. 251836\nFam. L-8\n{LIZARD}\nLocality Tanzania\nCollector W H Stanley"
FISH, FISH_MISREAD = "Protaspis", "Protaspsis"
FISH_LABEL = f"PF 5352\nField Museum of Natural History\n{FISH}\nGeography: USA: Wyoming: Bighorn County"


def most(units):
    """A label's units whose image names the text most of the readers wrote, where it is a
    text; uncertain elsewhere (test_step.seen_units names only what every reader wrote)."""
    def named(unit):
        texts = [span.text for span in unit.readers.values()]
        top = max(set(texts), key=texts.count)
        return unit.model_copy(update={"image": top}) if top and 2 * texts.count(top) > len(texts) else unit

    return units.model_copy(update={"units": [named(unit) for unit in units.units]})


def last(units):
    """A label's units whose image names the last reader's text at every unit."""
    return units.model_copy(update={"units": [
        unit.model_copy(update={"image": text}) if (text := list(unit.readers.values())[-1].text) else unit
        for unit in units.units]})


def lizard(tmp_path, monkeypatch, profile=HERPS3, image=most, first=None):
    """herps/img-0495: the first reader misspells the name and reads the collector's initial
    differently; every other reader writes the label as it is."""
    import test_step

    monkeypatch.setattr(test_step, "seen_units", image)
    first = first or LIZARD_LABEL.replace(LIZARD, LIZARD_MISREAD).replace("W H", "W T")
    names = [f"1{letter}" for letter in "ABC"[:len(profile.model_routes)]]
    texts = dict(zip(names, [first] + [LIZARD_LABEL] * (len(names) - 1)))
    candidates = [*[(KEY, reading, "No. 251836", "No. 251836") for reading, text in texts.items() if "251836" in text],
        *[("name", reading, name, name) for reading, text in texts.items()
            for name in (LIZARD_MISREAD, LIZARD) if name in text],
        *[("collectors", reading, text.splitlines()[-1].removeprefix("Collector "), text.splitlines()[-1])
            for reading, text in texts.items()]]
    return build_rig(tmp_path, first, LIZARD_LABEL, candidates=candidates, profile=profile)


# The expert of every other field finds nothing (script_for), so the collector stays open.
LIZARD_ANSWERS = {KEY: resolved("251836", reading="1B"), "name": resolved(LIZARD, reading="1B")}


def fish(tmp_path, monkeypatch):
    """vert-paleo/label: the first reader misspells the name and the county."""
    import test_step

    monkeypatch.setattr(test_step, "seen_units", most)
    first = FISH_LABEL.replace(FISH, FISH_MISREAD).replace("Bighorn", "Big Horn")
    candidates = [*[(KEY, reading, "PF 5352", "PF 5352") for reading in ("1A", "1B", "1C")],
        ("name", "1A", FISH_MISREAD, FISH_MISREAD), ("name", "1B", FISH, FISH), ("name", "1C", FISH, FISH),
        ("county", "1A", "Big Horn County", "Wyoming: Big Horn County"),
        *[("county", reading, "Bighorn County", "Wyoming: Bighorn County") for reading in ("1B", "1C")]]
    return build_rig(tmp_path, first, FISH_LABEL, candidates=candidates, profile=BONES3)


FISH_ANSWERS = {KEY: resolved("PF 5352", reading="1B"), "name": resolved(FISH, reading="1B")}


@pytest.mark.parametrize(("make", "profile", "answers", "name", "number", "open_field"), [
    (lizard, HERPS3, LIZARD_ANSWERS, LIZARD, "251836", "collectors"),
    (fish, BONES3, FISH_ANSWERS, FISH, "PF 5352", "county"),
], ids=["herps-0495", "vert-paleo-label"])
def test_one_reader_of_three_who_misspells_the_name_does_not_hold_the_record(
        make, profile, answers, name, number, open_field, tmp_path, monkeypatch):
    """Two of three readers write the name, the first pass names their text on the image, the
    expert settles it and the second opinion sees the same name. The third reader's spelling
    is a difference the harness resolved; the label's doubt stays beside the record, with its
    flags, and the optional field no expert settled stays open."""
    rig = make(tmp_path, monkeypatch)
    (region,) = (item.id for item in rig.specimen.run.regions)
    assert len({item.route_id for item in rig.specimen.run.observations}) == 3
    run = finished(rig, profile, answers, {"name": name})
    value = run.fields["name"]
    assert (run.fields[KEY].state, run.fields[KEY].parsed) == (ValueState.SUPPORTED, number)
    assert (value.state, value.literal) == (ValueState.SUPPORTED, name)
    # One reader's row contradicts the name; the other two support it.
    relations = sorted(value.evidence_relations[row.id] for row in run.evidence
        if row.id in value.evidence_ids and row.kind == "literal")
    assert relations == ["contradicts", "supports", "supports"]
    assert run.fields[open_field].state == ValueState.NOT_PRESENT
    doubt = f"unresolved_transcription:{region}"
    assert field_step.read_alike(run, region, [doubt]) == {KEY, "name"}
    assert (run.disposition, run.reasons) == (Disposition.CLEARED, [])
    assert {doubt, f"mandatory_unresolved:{open_field}", "label_unsettled:name"} <= set(run.open_reasons)


def test_a_name_the_image_does_not_name_is_still_held_when_most_readers_wrote_it(tmp_path, monkeypatch):
    """The same label, and the first pass names nothing where the readers differ: the two
    readers' agreement alone backs the name, which clears nothing."""
    import test_step

    rig = lizard(tmp_path, monkeypatch, image=test_step.seen_units)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS3, LIZARD_ANSWERS, {"name": LIZARD})
    assert "name" not in field_step.read_alike(run, region, [f"unresolved_transcription:{region}"])
    assert run.disposition == Disposition.REVIEW


def test_each_of_the_readers_who_wrote_the_name_needs_the_image_to_name_their_text(tmp_path, monkeypatch):
    """The settled record of the test above, and then the first pass's judgement where the
    readers differ is taken away: the label's cleared settlement alone does not carry the
    name past the readers' doubt."""
    from specimen_digitization.application.reading_units import UNCERTAIN

    rig = lizard(tmp_path, monkeypatch)
    run = rig.specimen.run
    (region,) = (item.id for item in run.regions)
    settle(rig, script_for(rig, **LIZARD_ANSWERS))
    doubt = f"unresolved_transcription:{region}"
    assert field_step.cleared_code("name", region) in [item.reason_code for item in run.findings]
    assert field_step.read_alike(run, region, [doubt]) == {KEY, "name"}
    (unit,) = (unit for label in run.reading_units for unit in label.units
        if {span.text for span in unit.readers.values()} == {"Cordylus", "Coradylus"})
    unit.image = UNCERTAIN
    assert field_step.read_alike(run, region, [doubt]) == {KEY}
    holds, _ = field_step.split_reasons(run, [doubt], mandatory=HERPS3.mandatory_fields)
    assert holds == [doubt]


def test_one_reader_of_two_is_not_most_readers(tmp_path, monkeypatch):
    """Two readers, one spelling each, and the first pass names the second reader's: the label
    settles the name on the image, and the readers' doubt still reaches it."""
    rig = lizard(tmp_path, monkeypatch, profile=HERPS, image=last)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS, LIZARD_ANSWERS, {"name": LIZARD})
    value, doubt = run.fields["name"], f"unresolved_transcription:{region}"
    assert (value.state, value.literal) == (ValueState.SUPPORTED, LIZARD)
    assert field_step.cleared_code("name", region) in [item.reason_code for item in run.findings]
    assert "name" not in field_step.read_alike(run, region, [doubt])
    assert run.disposition == Disposition.REVIEW and doubt in run.reasons


def test_most_readers_never_stand_in_for_all_on_the_catalogue_number(tmp_path, monkeypatch):
    """One reader of three did not write the number's line at all. The number may settle from
    the two who did, on the image; with no code to confirm it, the label's doubt reaches it."""
    first = LIZARD_LABEL.replace("No. 251836", "No.").replace("W H", "W T")
    rig = lizard(tmp_path, monkeypatch, first=first)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS3, LIZARD_ANSWERS, {"name": LIZARD})
    number, doubt = run.fields[KEY], f"unresolved_transcription:{region}"
    assert (number.state, number.parsed) == (ValueState.SUPPORTED, "251836")
    assert field_step.cleared_code(KEY, region) in [item.reason_code for item in run.findings]
    assert KEY not in field_step.read_alike(run, region, [doubt]) and "name" in field_step.read_alike(run, region, [doubt])
    assert run.disposition == Disposition.REVIEW and doubt in run.reasons


def test_a_reason_that_names_the_name_keeps_the_doubt_on_it(tmp_path, monkeypatch):
    rig = lizard(tmp_path, monkeypatch)
    (region,) = (item.id for item in rig.specimen.run.regions)
    run = finished(rig, HERPS3, LIZARD_ANSWERS, {"name": "Cordylus cordylus"})
    assert run.disposition == Disposition.REVIEW
    assert {f"unresolved_transcription:{region}", f"marked:name:{region}:{second_opinion.DIFFERS}"} <= set(run.reasons)
    assert "name" not in field_step.read_alike(run, region, run.reasons)


# A number one label writes whole and another writes differently -------------------------------
# What the reviews of a4133889 and ce315f0d found: a check keyed on the answer's spelling
# ("P 10018" in the text) is blind to the same number in another spacing on another label.


@pytest.mark.parametrize(("line", "places"), [
    ("P 10018", [True]), ("FMNH P 10018.", [True]), ("No. P10018,", [True]), ("p. 10018", [True]),
    ("Field No. P10018", [True]),  # whole; what its line says is checks.OTHER_NUMBER's to read
    ("P10018/1", [False]), ("P 10018/1", [False]), ("P 10018-a", [False]), ("P10018a", [False]),
    ("P 100189", [False]), ("XP 10018", [False]), ("P 10018 and P10018b", [True, False]),
    ("P-10018", [False]), ("P#10018a", [False]), ("P. - 10018", [False]), ("P ---- 10018", [False]),
    ("Field No. P    10018", [True]), ("P\t \t10018", [True]), ("10018      P", [True]),
    ("P 10019", []), ("10018", []), ("Sandusky, Ohio", []),
])
def test_every_place_a_line_writes_a_numbers_characters_is_whole_or_not(line, places):
    rule = FOSSILS.catalogue_number
    assert rule.read("P10018") == "P 10018"
    assert [whole for _, _, whole in rule.written("P 10018", line)] == places


@pytest.mark.parametrize("profile", list(DECLARED.values()), ids=list(DECLARED))
def test_every_spelling_the_rule_reads_is_a_whole_place_of_its_number(profile):
    """The scan and the rule cannot disagree about a whole number: whatever `read` takes,
    in any spacing, `written` finds on the line, whole, at the number's own text."""
    rule = profile.catalogue_number
    series = [*rule.prefixes, *(".".join(prefix) + "." for prefix in rule.prefixes)] or [""]
    gaps = ["", " ", "  ", "    ", "\t", " \t ", " " * 12]
    spellings = [f"{lead}{name}{gap}{'1' * rule.min_digits}" for name in series for gap in (gaps if name else [""])
        for lead in ("", "FMNH ", "fmnh#")]
    if rule.prefix_after:
        spellings += [f"{'1' * rule.min_digits}{gap}{name}" for name in series for gap in gaps]
    read = [text for text in spellings if rule.read(text)]
    assert len(read) >= (len(gaps) if rule.prefixes else 1)
    for text in read:
        line = f"Field No. {text} and more"
        # A full stop at the number's end is a mark at its edge, not its text (numbers).
        assert rule.written(rule.read(text), line) == [(10, 10 + len(text.rstrip(".")), True)], text


def test_a_word_after_the_number_that_starts_with_its_series_letter_is_no_series():
    """fossil-inverts/p1035-label in the paid sample: "Catalog #: P 1035 # pieces: 1". The
    profile also takes the series after the digits ("56649 UC"), and "pieces" starts with P."""
    rule = FOSSILS.catalogue_number
    assert rule.prefix_after
    assert [whole for _, _, whole in rule.written("P 1035", "Catalog #: P 1035 # pieces: 1")] == [True]
    assert [whole for _, _, whole in rule.written("P 1035", "P 1035 pieces")] == [True]
    assert [whole for _, _, whole in rule.written("P 1035", "1035 P and 1035-P. and 21035 P")] == [True, False, False]


def test_a_bare_numbers_places_are_its_digits_wherever_they_stand():
    rule = BIRDS.catalogue_number
    assert rule.written("394548", "No. 394548") == [(4, 10, True)]
    assert [whole for _, _, whole in rule.written("394548", "39454899 and PE394548 and 394548/1")] == [False] * 3


# Every character str.isspace takes that a line can hold: readers write a no-break space as
# readily as a plain one, and a number stands apart beside any of them.
SPACES = ("\u00a0", "\u1680", "\u2002", "\u2003", "\u2009", "\u202f", "\u205f", "\u3000", "\t")
# A reader that repeats a heading until its answer is cut off, as a model stuck in a loop
# writes; and one that repeats it more often than any label prints words before its number.
# The first is as long as a candidate's literal may be (2,000 characters).
ENDLESS = pytest.param("No " * 650 + "P10018", "catalogue_literal_not_whole", id="a-heading-650-times")
MANY = "No. " * 40 + "P10018"
# What stands between a word and the number after it on a label or in a reading, alone and
# mixed: none of it is a letter, a digit, a comma, a semicolon, a bracket or a quotation mark.
MARKS = (":", ".", " #", ": #", "# :", ". :", ":#.", " -", "-", " --", " /", " =", "=", " +", " *", " ~", " |", " &", " _",
    " \u2014", " \u2013", " \u2192", " \u2116", "\u2116 #", " \u00b0 :", "\u00a0-\u00a0", " - # : ")


@pytest.mark.parametrize(("other", "code"), [
    ("P10018/1", "catalogue_literal_not_whole"), ("P 10018/1", "catalogue_literal_not_whole"),
    ("P10018-a", "catalogue_literal_not_whole"), ("FMNH P10018/2", "catalogue_literal_not_whole"),
    ("P10018a", "catalogue_literal_not_whole"), ("p10018A", "catalogue_literal_not_whole"),
    ("Field No. P10018", "catalogue_other_number"), ("Loan: P.10018", "catalogue_other_number"),
    ("USNM P10018", "catalogue_literal_not_whole"), ("XP10018", "catalogue_literal_not_whole"),
    ("P-10018a", "catalogue_literal_not_whole"), ("P#10018", "catalogue_literal_not_whole"),
    # What the review of 21bb1c5e found: a spacing the rule reads and a capped scan did not.
    ("Field No. P    10018", "catalogue_other_number"), ("Loan: P\t\t\t\t\t10018", "catalogue_other_number"),
    ("USNM 10018          P", "catalogue_literal_not_whole"),
    # What the review of 5867ef09 found, and what its fix turned up: a heading repeated without
    # end (it raised RecursionError), and a line whose second place for the number hid its first.
    ENDLESS, pytest.param("No. " * 20000 + "P10018", "catalogue_literal_not_whole", id="a-heading-20000-times"),
    pytest.param(MANY, "catalogue_literal_not_whole", id="a-heading-40-times"),
    ("USNM P10018, No. P10018", "catalogue_literal_not_whole"),
    ("No. P10018, USNM P10018", "catalogue_literal_not_whole"), ("Type P10018; P10018", "catalogue_literal_not_whole"),
    # What the review of f3267b42 found: a space that is not the plain one hid the word before the number.
    *((f"USNM{space}P10018", "catalogue_literal_not_whole") for space in SPACES),
    ("U.S.N.M.\u00a0\u00a0P10018", "catalogue_literal_not_whole"), ("Type:\u00a0P10018", "catalogue_literal_not_whole"),
    # What the review of fb36f32a found: marks the rule did not list, or listed and met mixed, hid it too.
    ("USNM: # P10018", "catalogue_literal_not_whole"), ("USNM - P10018", "catalogue_literal_not_whole"),
    ("USNM / P10018", "catalogue_literal_not_whole"), ("USNM = P10018", "catalogue_literal_not_whole"),
    ("Type \u2014 P10018", "catalogue_literal_not_whole"), ("No. P10018, USNM. : P10018", "catalogue_literal_not_whole"),
])
def test_a_number_another_label_writes_differently_does_not_settle(other, code):
    """Two readers write "P 10018" on one label and two write `other` on another. The answer's
    spelling is in neither of the second label's texts, and its lines list no second number."""
    from specimen_digitization.field_research import checks

    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    assert checks.catalogue_refusal(rule, "P 10018", ["P 10018", "P 10018", "P10018", "FMNH P. 10018"], heads) is None
    refusal = checks.catalogue_refusal(rule, "P 10018", ["P 10018", "P 10018", other, other], heads)
    assert refusal is not None and refusal[0] == code


@pytest.mark.parametrize("other", ["P10018/1", "P10018a", "Field No. P10018", "Field No. P    10018",
    pytest.param(MANY, id="a-heading-40-times"), "USNM P10018, No. P10018", "USNM\u00a0P10018", "USNM: # P10018",
    "USNM - P10018"])
def test_the_expert_refuses_a_number_another_label_writes_differently(other):
    script = Script(call("check_catalog_number", literal="P 10018"), answer("P 10018"),
        {"outcome": "several_possibilities", "options": ["P 10018", "P10018"], "explanation": "Labels differ."})
    ask(script, FOSSILS, KEY, four("P 10018", other), offered("P 10018", "P10018"))
    assert len(retries(script.seen[2][0])) == 1


@pytest.mark.parametrize(("other", "refusal"), [("P10018a", "catalogue_literal_not_whole"),
    ("P10018/1", "catalogue_literal_not_whole"), ("Field No. P10018", "catalogue_other_number"),
    ("Field No. P    10018", "catalogue_other_number"), ENDLESS,
    ("USNM P10018, No. P10018", "catalogue_literal_not_whole"), ("USNM\u00a0P10018", "catalogue_literal_not_whole"),
    ("USNM: # P10018", "catalogue_literal_not_whole"), ("USNM - P10018", "catalogue_literal_not_whole")])
def test_the_step_refuses_a_number_another_label_writes_differently(other, refusal, tmp_path):
    """Through the step, as test_one_number_spaced_two_ways_on_two_labels_settles: label 2's
    readers agree with each other, and the scripted answer never met the expert's check."""
    rig = headed(FOSSILS, tmp_path, **{KEY: "P 10018", "name": "Trilobita"})
    two_labels(rig, KEY, "P 10018", other)
    settle(rig, script_for(rig, **{KEY: resolved("P 10018"), "name": resolved("Trilobita")}))
    run = rig.specimen.run
    number = run.fields[KEY]
    assert len(run.regions) == 2
    assert number.state == ValueState.UNRESOLVED and not number.parsed
    assert f"mandatory_unresolved:{KEY}" in run.reasons and run.disposition == Disposition.REVIEW
    from specimen_digitization.field_research import checks

    texts = [item.literal_text for item in run.observations]
    assert checks.catalogue_refusal(FOSSILS.catalogue_number, "P 10018", texts, headings(FOSSILS))[0] == refusal


def test_the_expert_is_never_asked_about_readings_too_long_for_it():
    """A reading of thousands of characters never reaches the expert's check: its input is
    refused whole before a model is called, and the field is left for the step to hold."""
    script = Script(answer("P 10018"))
    outcome = ask(script, FOSSILS, KEY, four("P 10018", "No. " * 1100 + "P10018"), offered("P 10018", "P10018"))
    assert (outcome.answer, outcome.failure, len(script.seen)) == (None, "input_too_large", 0)


@pytest.mark.parametrize("line", ["No. P10018 (P10018)", "Cat. No. P 10018; FMNH P10018", "P10018, P. 10018"])
def test_a_line_that_writes_the_number_twice_as_its_own_settles(line):
    from specimen_digitization.field_research import checks

    assert checks.catalogue_refusal(FOSSILS.catalogue_number, "P 10018", ["P 10018", "P 10018", line, line], headings(FOSSILS)) is None


def test_no_more_words_lead_up_to_a_number_than_a_label_prints():
    """Sixteen whole phrases before a number are its own words and seventeen are not, however
    many follow: the reading of a line is bounded, and what it cannot read is refused."""
    from specimen_digitization.application.collection_profiles import _LEAD_WORDS

    rule = FOSSILS.catalogue_number
    assert _LEAD_WORDS == 16
    assert rule.writes("No. " * 16 + "P10018", "P10018")
    assert rule.writes("Field Museum of Natural History Cat. No. P10018", "P10018")
    for count in (17, 18, 1100, 20000):
        assert not rule.writes("No. " * count + "P10018", "P10018")


def test_a_reader_stuck_on_one_line_is_read_in_a_moment():
    """Thirty-six thousand characters on one line, as a reader that repeats itself until it
    is cut off writes them. The check answers; before, it took minutes or never returned."""
    import time

    from specimen_digitization.field_research import checks

    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    began = time.perf_counter()
    for unit, code in (("No. P10018, ", None), ("No. P10018 ", "catalogue_literal_not_whole"),
            ("P10018/1 ", "catalogue_literal_not_whole"), ("No. ", "catalogue_literal_not_whole")):
        line = (unit * 3000).strip() + (" P10018" if unit == "No. " else "")
        refusal = checks.catalogue_refusal(rule, "P10018", [line, line, line], heads)
        assert (refusal and refusal[0]) == code, unit
    assert time.perf_counter() - began < 30


def test_a_run_of_letters_and_full_stops_no_word_is_as_long_as_is_refused_unread():
    """A reader stuck on "a.a.a." writes thousands of letters and full stops in a row. Looking
    for a word in them took the square of their number (nine seconds for 36,000 characters);
    the run is given as too many words instead, and the number after it is refused."""
    from specimen_digitization.application.collection_profiles import _LEAD_WORDS, _WORD_CHARS, _words_before
    from specimen_digitization.field_research import checks

    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    for run in ("a." * 18000 + "x", "No." * 12000, "a" * 36000, "a1." * 12000 + "x"):
        line = f"{run} P10018"
        assert len(_words_before(line, len(run) + 1)) > _LEAD_WORDS, run[:6]
        assert checks.catalogue_refusal(rule, "P10018", ["P10018", line, line], heads)[0] == "catalogue_literal_not_whole"
    # A run a label can print is read as before: sixteen words joined by full stops, and the museum's name.
    assert _WORD_CHARS >= 16 * 32
    assert rule.writes("Cat.No." * 8 + " P10018", "P10018") and not rule.writes("Cat.No." * 9 + " P10018", "P10018")
    assert rule.writes("F.M.N.H. P10018", "P10018") and rule.writes("Field.Museum.of.Natural.History.Cat.No. P10018", "P10018")


def _plain_words_before(left):
    """The words before a number as the unwindowed search reads them, one whole-text search a word."""
    from specimen_digitization.application.collection_profiles import _ATTACHED, _LEAD_WORDS

    found = []
    while len(found) <= _LEAD_WORDS and (match := _ATTACHED.search(left)) is not None:
        found.append(match[1].replace(".", "").casefold())
        left = left[:match.start()]
    return tuple(reversed(found))


def test_the_words_before_a_number_are_read_alike_from_a_window_and_from_the_whole_line():
    """_words_before starts each search at the run of characters a word and its attaching
    marks can be made of. Whatever the line, that reads the words the whole-line search reads."""
    import random

    from specimen_digitization.application.collection_profiles import _words_before

    pieces = ["No.", "Cat. No.", "Field Museum", "F.M.N.H.", "U.S.N.M.", "xF.M.", "a.b", "A.B.", "Type", ",", ";", "(", "#", ":",
        ".", "..", "-", chr(0x2116), chr(0xb0), chr(0xba), chr(0xba) + ".", "x", "10018", "P.", "_", "=", "  ", "\t", *SPACES,
        "/", "+", "~", "&", chr(0x2014), "'", '"', ")", "[", "}", *MARKS]
    chooser = random.Random(8)
    for _ in range(4000):
        line = "".join(chooser.choice(pieces) + chooser.choice(["", " ", "  ", ". ", ": "]) for _ in range(chooser.randint(0, 12)))
        for end in {0, len(line) // 2, len(line)}:
            assert _words_before(line, end) == _plain_words_before(line[:end]), (line, end)


@pytest.mark.parametrize("profile", DECLARED.values(), ids=DECLARED)
def test_a_line_full_of_numbers_lists_each_longest_number_once(profile):
    """A longer number hides the shorter ones inside it wherever it stands on a long line:
    `numbers` looks for it among a number's neighbours, and its neighbours are enough."""
    rule = profile.catalogue_number
    series = rule.prefixes[0] if rule.prefixes else ""
    one = f"FMNH {series} {'1' * rule.min_digits}".replace("  ", " ")
    assert rule.read(one)
    for joint in (", ", " ; ", " x "):
        line = joint.join([one] * 40)
        assert [line[start:end] for start, end, _ in rule.numbers(line)] == [one] * 40


@pytest.mark.parametrize("mark", MARKS)
def test_no_mark_between_hides_the_word_before_a_number(mark):
    """Another collection's or kind's word is seen across any marks, in any number and order,
    and the number's own heading and the museum's name lead up to it across the same marks.
    So are the series letters after a bare number."""
    from specimen_digitization.field_research import checks

    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    for word in ("USNM", "U.S.N.M", "Type", "Loc", "PE 5"):
        line = f"{word}{mark} P10018"
        refusal = checks.catalogue_refusal(rule, "P 10018", ["P 10018", "P 10018", line, line], heads)
        assert refusal is not None and refusal[0] == "catalogue_literal_not_whole", line
    for word in ("No", "Cat. No", "Field Museum", "FMNH"):
        line = f"{word}{mark} P10018"
        assert checks.catalogue_refusal(rule, "P 10018", ["P 10018", "P 10018", line, line], heads) is None, line
    bare = BIRDS.catalogue_number
    assert not bare.writes(f"394548 {mark.strip()} UC", "394548") and not bare.writes(f"394548 {mark.strip()} U.S.N.M.", "394548")
    # A full stop that stands apart after a bare number is read with the number, as before.
    assert bare.writes(f"394548 {mark.strip()} Tanzania", "394548") or mark.strip().startswith(".")


@pytest.mark.parametrize("line", ["Illinois, P10018", "Mazon Creek; P10018", "Illinois (P10018)", "Illinois [P10018]",
    'Illinois "P10018"', "Illinois 'P10018'", "Illinois, No. - P10018", "Carbondale Fm.; Field Museum: # P10018"])
def test_a_mark_that_ends_a_run_of_words_still_ends_it(line):
    """A comma, a semicolon, a bracket and a quotation mark separate what a label lists: the
    words before one say nothing of the number after it."""
    from specimen_digitization.field_research import checks

    assert checks.catalogue_refusal(FOSSILS.catalogue_number, "P 10018", ["P 10018", "P 10018", line, line], headings(FOSSILS)) is None


@pytest.mark.parametrize("space", SPACES)
def test_any_space_before_or_after_a_number_is_a_space(space):
    """The number's own heading and the museum's name lead up to it across any space, another
    word is seen across any space, and so are the series letters after a bare number."""
    from specimen_digitization.field_research import checks

    rule, heads = FOSSILS.catalogue_number, headings(FOSSILS)
    for line in (f"No.{space}P10018", f"Field{space}Museum{space}P10018", f"FMNH{space}P10018"):
        assert checks.catalogue_refusal(rule, "P 10018", ["P 10018", "P 10018", line, line], heads) is None, line
    assert not rule.writes(f"Loc.{space}P10018", "P10018", heads)
    bare = BIRDS.catalogue_number
    assert bare.writes("FIELD MUSEUM 394548 NATURAL HISTORY", "394548") and bare.writes(f"394548{space}Tanzania", "394548")
    assert not bare.writes(f"394548{space}UC", "394548") and not bare.writes(f"394548{space}U.S.N.M.", "394548")


def test_not_catalogued_is_read_across_any_space():
    from specimen_digitization.field_research import checks

    for space in (" ", *SPACES):
        refusal = checks.catalogue_refusal(FOSSILS.catalogue_number, "P 10018", ["P 10018", f"P 10018 not{space}catalogued"], ())
        assert refusal is not None and refusal[0] == "catalogue_uncatalogued"


# What the full run of 2026-12-04 showed (paid-full-profiles-1, Fossil Invertebrates) ------------

MODERN = "PE 56476 - FIELD MUSEUM - PALEONTOLOGY"
PRINTED = "No. P 11105   2 Specimen"
TRILOBITE = "Dalmanites"
# A line the cut leaves whole (CatalogueNumberRule.alone), the number an expert reads in it, and
# whether the place check lets that number settle (checks.catalogue_refusal).
FILED_LINES = [
    (FOSSILS, MODERN, "PE 56476", True),
    (FOSSILS, PRINTED, "P 11105", True),
    (FOSSILS, "Catalog #: P 1035 G-10588", "P 1035", True),
    (BIRDS, "No. 12345 Chicago", "12345", True),
    (BIRDS, "Field No. 12345", "12345", False),
    (BIRDS, "Coll. No. 12345", "12345", False),
    (BIRDS, "No. of specimens 12345", "12345", False),
    (BIRDS, "No. 12345 67890", "12345", False),
    (HERPS, "Acc. No. 251836", "251836", False),
    (HERPS, "Loan No. 251836", "251836", False),
    (FOSSILS, "Loc. No. P 10018", "P 10018", False),
    (FOSSILS, "USNM P 10018 - Paleontology", "P 10018", False),
]


def settled_number(tmp_path, profile, line, number, *, file_the_line):
    candidates = [*(filed(**{KEY: line}) if file_the_line else ()), *filed(name=TRILOBITE)]
    rig = build_rig(tmp_path, f"{line}\n{TRILOBITE}", candidates=candidates, profile=profile)
    run = finished(rig, profile, {KEY: resolved(number), "name": resolved(TRILOBITE)}, {"name": TRILOBITE})
    value = run.fields[KEY]
    return value.state == ValueState.SUPPORTED, value.parsed, run.disposition


@pytest.mark.parametrize(("profile", "line", "number", "settles"), FILED_LINES)
def test_a_line_filed_as_the_numbers_candidate_changes_nothing_the_readings_do_not(
        profile, line, number, settles, tmp_path):
    """fossil-inverts/pe56476-label: the organiser filed the label's whole first line as the
    number's candidate, and the expert's "PE 56476" was refused as a piece of a candidate, while
    the same readings with nothing filed settled it. The readings decide, by the place check;
    the organiser's filing of a line that is no number decides nothing."""
    rule = profile.catalogue_number
    assert rule.read(line) is None and rule.alone(line, headings(profile)) is None
    with_line = settled_number(tmp_path / "filed", profile, line, number, file_the_line=True)
    without = settled_number(tmp_path / "not-filed", profile, line, number, file_the_line=False)
    assert with_line == without
    expected = (True, rule.read(number), Disposition.CLEARED) if settles else (False, None, Disposition.REVIEW)
    assert with_line == expected
    from specimen_digitization.field_research import checks

    assert (checks.catalogue_refusal(rule, number, [f"{line}\n{TRILOBITE}"], headings(profile)) is None) is settles


def test_only_a_line_that_is_no_number_leaves_the_tasks_candidates(tmp_path):
    rig = build_rig(tmp_path, f"{MODERN}\n{TRILOBITE}", f"PE 56476\n{TRILOBITE}",
        candidates=[(KEY, "1A", MODERN, MODERN), (KEY, "1B", "PE 56476", "PE 56476"), *filed(name=TRILOBITE)],
        profile=FOSSILS)
    run = rig.specimen.run
    tasks = {task.key: task for task in field_step.build_tasks(run)[1]}
    assert [(c.reading, c.literal) for c in tasks[KEY].candidates] == [("1B", "PE 56476")]
    assert sorted(c.reading for c in tasks["name"].candidates) == ["1A", "1B"]
    # The rows the organiser's step stored, and its value, are as they were handed over.
    assert sorted(row.excerpt for row in run.evidence if row.kind == "literal" and "56476" in row.excerpt) == [
        "PE 56476", MODERN]


def test_an_insect_runs_tasks_keep_a_candidate_that_is_no_number(tmp_path):
    line = "No. 251836"
    rig = build_rig(tmp_path, f"{line}\nChicago",
        candidates=[("fmnh_ins_number", name, line, line) for name in ("1A", "1B")])
    tasks = {task.key: task for task in field_step.build_tasks(rig.specimen.run)[1]}
    assert [c.literal for c in tasks["fmnh_ins_number"].candidates] == [line, line]


def test_one_number_on_two_labels_settles_when_one_label_was_filed_as_its_line(tmp_path):
    """fossil-inverts/p11105-label: label 1 prints "No. P 11105   2 Specimen", label 2 writes
    "P11105". Filed as its line, label 1's candidate made one number two options."""
    rig = headed(FOSSILS, tmp_path, **{KEY: PRINTED, "name": "Trilobita"})
    two_labels(rig, KEY, PRINTED, "P11105")
    tasks = {task.key: task for task in field_step.build_tasks(rig.specimen.run)[1]}
    assert {(c.reading, c.literal) for c in tasks[KEY].candidates} == {("2A", "P11105"), ("2B", "P11105")}
    settle(rig, script_for(rig, **{KEY: resolved("P 11105"), "name": resolved("Trilobita")}))
    number = rig.specimen.run.fields[KEY]
    assert (number.state, number.literal, number.parsed) == (ValueState.SUPPORTED, "P 11105", "P 11105")
    assert not [code for code in rig.specimen.run.reasons if KEY in code]


COUNTED = "catalogue_other_number"


@pytest.mark.parametrize("line", [
    "No. PE 53646                                      Specimens 2",  # fossil-inverts/pe53646-label, reader A
    "No. PE 53646 Specimens. 2",
    "FMNH PE 53646   Specimens: 2",
    "PE 53646 examples 2",
    "No. PE 53646 Specimens 2, Specimens 2",
])
def test_a_number_written_with_its_series_before_the_heading_specimens_is_no_count(line):
    """The printed heading "Specimens" and its count follow the number on the label's first
    line. The count pattern read the number's own digits as "53646 specimens", and only when a
    space stood between the series and the digits: "PE53646   Specimens 2" settled all along."""
    from specimen_digitization.field_research import checks

    rule = FOSSILS.catalogue_number
    assert checks.catalogue_refusal(rule, "PE 53646", [line], headings(FOSSILS)) is None
    assert checks.catalogue_refusal(rule, "PE53646", ["No. PE53646   Specimens 2"], headings(FOSSILS)) is None


@pytest.mark.parametrize(("profile", "literal", "line"), [
    (BIRDS, "394548", "394548 specimens"),  # digits with no series stay a count
    (BIRDS, "394548", "No. 394548   Specimens 2"),
    (HERPS, "251836", "251836 examples"),
    (FOSSILS, "PE 53646", "PE 53646 specimens"),  # no count of its own after the word
    (FOSSILS, "PE 53646", "No. PE 53646   Specimens"),
    (FOSSILS, "PE 53646", "No. PE 53646 specimens examined 2"),
    (MINERALS, "E 25", "E 25 specimens"),  # a one-letter series and two digits
    (MINERALS, "E 25", "E 25 Specimens 2, 30 specimens"),  # the second count is not the number's
    (FOSSILS, "PE 53646", "PE 53646, 2 specimens"),  # the count's digits are not the number's
    (FOSSILS, "PE 53646", "2 specimens PE 53646"),
    (FOSSILS, "PE 53646", "No. of specimens PE 53646"),
    (FOSSILS, "PE 53646", "PE 53646 Specimens 2 Loan: 7"),  # another marker after the heading
    (FOSSILS, "PE 53646", "Field No. PE 53646 Specimens 2"),
    (FOSSILS, "PE 53646", "Count: PE 53646 Specimens"),
])
def test_every_other_count_and_marker_on_the_numbers_line_still_refuses(profile, literal, line):
    from specimen_digitization.field_research import checks

    refusal = checks.catalogue_refusal(profile.catalogue_number, literal, [line], headings(profile))
    assert refusal is not None and refusal[0] == COUNTED


def test_a_number_before_the_heading_specimens_settles_through_the_step(tmp_path):
    line = "No. PE 53646   Specimens 2"
    rig = build_rig(tmp_path, f"{line}\n{TRILOBITE}",
        candidates=[*[(KEY, name, "PE 53646", line) for name in ("1A", "1B")], *filed(name=TRILOBITE)], profile=FOSSILS)
    run = finished(rig, FOSSILS, {KEY: resolved("PE 53646"), "name": resolved(TRILOBITE)}, {"name": TRILOBITE})
    number = run.fields[KEY]
    assert (number.state, number.literal, number.parsed) == (ValueState.SUPPORTED, "PE 53646", "PE 53646")
    assert (run.disposition, run.reasons) == (Disposition.CLEARED, [])
