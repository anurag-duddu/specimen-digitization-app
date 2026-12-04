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
