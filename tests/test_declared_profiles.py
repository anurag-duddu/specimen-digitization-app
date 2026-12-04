"""A profile that declares its own fields (collections program, 2026-12-03): the schema, the
catalogue-number rule, the per-field tools, the ontology text, and the nine collections'
published profiles. The insect profile declares none and its digests stand."""

from __future__ import annotations

import json

import pytest
from declared_profile_support import FIELDS, PINNED_ALLOWANCE_MICROS, at_the_pinned_allowance, declared_profile
from pydantic import ValidationError

from specimen_digitization import ontology
from specimen_digitization.application import collection_profiles as cp
from specimen_digitization.application.domain import MANDATORY, LookupStatus
from specimen_digitization.application.field_validators import catalog_number_validator
from specimen_digitization.field_research import checks, contracts

INSECTS_DIGEST = "d6ed31dd5cb02d504d3c14fe5f37d8552228918436437bedb9bac7c45bca9302"  # pragma: allowlist secret
NVIDIA_READERS_DIGEST = "1e12799fce730bf224cb7db94e4bccc3899394041bbdc49eace388af707c21b1"  # pragma: allowlist secret


def published(environ=None):
    return cp.published_registry(environ={} if environ is None else environ)


def insects(environ=None):
    [profile] = [p for p in published(environ).profiles if p.id == "zoology_insects_slides"]
    return profile


def declared():
    return [p for p in published().profiles if p.declares_fields]


def test_the_insect_profile_declares_nothing_and_keeps_its_digests():
    profile = insects()
    assert not profile.declares_fields and profile.fields == () and profile.field_spec("taxon") is None
    # The digests were pinned at the allowance of 2026-11-20; apart from the allowance, which is
    # part of the digest and is pinned in tests/test_lane_allowance.py, nothing has changed.
    assert at_the_pinned_allowance(profile).digest == INSECTS_DIGEST
    assert at_the_pinned_allowance(insects({"SPECIMEN_NVIDIA_STAGES": "readers"})).digest == NVIDIA_READERS_DIGEST
    assert (profile.digest == INSECTS_DIGEST) is (
        profile.processing.program_allowance.allowance_micros == PINNED_ALLOWANCE_MICROS)
    dumped = profile.model_dump(mode="json")
    assert not {"fields", "catalogue_number", "collection_name", "specimen_term", "not_on_label_fields"} & set(dumped)


def test_the_shared_and_insect_only_keys_are_the_twenty_between_them():
    assert cp.SHARED_FIELD_KEYS | cp.INSECT_ONLY_FIELD_KEYS == set(MANDATORY)
    assert not cp.SHARED_FIELD_KEYS & cp.INSECT_ONLY_FIELD_KEYS
    assert all(group <= cp.SHARED_FIELD_KEYS for group in cp.SHARED_FIELD_GROUPS)


def test_a_declared_profile_roundtrips_and_pins_its_own_rules():
    profile = declared_profile()
    assert profile.declares_fields and profile.field_spec("horizon").kind == "text"
    again = cp.CollectionProfile.model_validate(profile.model_dump(mode="json"))
    assert again == profile and again.digest == profile.digest
    changed = declared_profile(not_on_label_fields=["horizon"])
    assert changed.digest != profile.digest


def spec(**changes):
    return {**FIELDS[1], **changes}


@pytest.mark.parametrize("changes", [
    {"collection_name": None},
    {"specimen_term": None},
    {"catalogue_number": None},
    {"fields": [FIELDS[0], *FIELDS[2:]]},  # the declared keys are the mandatory then the optional
    {"fields": [*FIELDS[:1], spec(kind="identifier"), *FIELDS[2:]]},  # two identifiers
    {"fields": [*FIELDS[:1], spec(kind="shared"), *FIELDS[2:]]},  # a text key called shared
    {"fields": [*FIELDS[:1], spec(sources=["Bad Id"]), *FIELDS[2:]]},
    {"fields": [*FIELDS[:1], spec(sources=["mindat", "mindat"]), *FIELDS[2:]]},
    {"fields": [{**FIELDS[0], "sources": ["mindat"]}, *FIELDS[1:]]},  # the identifier is not looked up
    {"catalogue_number": {"field": "name", "prefixes": ["PE"], "min_digits": 1, "max_digits": 7}},
    {"catalogue_number": {"field": "catalogue_number", "min_digits": 1, "max_digits": 7}},  # no form
    {"catalogue_number": {"field": "catalogue_number", "prefixes": ["pe"], "min_digits": 1, "max_digits": 7}},
    {"catalogue_number": {"field": "catalogue_number", "prefixes": ["PE"], "min_digits": 5, "max_digits": 4}},
    {"catalogue_number": {"field": "catalogue_number", "bare": True, "prefix_after": True, "min_digits": 1,
        "max_digits": 7}},
    {"not_on_label_fields": ["catalogue_number"]},
    {"not_on_label_fields": ["horizon", "horizon"]},
    {"not_on_label_fields": ["habitat"]},
])
def test_a_declared_profile_is_whole_or_refused(changes):
    with pytest.raises(ValidationError):
        declared_profile(**changes)


@pytest.mark.parametrize("key", sorted(cp.INSECT_ONLY_FIELD_KEYS))
def test_no_other_profile_declares_an_insect_only_key(key):
    for kind in ("text", "shared", "identifier"):
        with pytest.raises(ValidationError):
            cp.FieldSpec(key=key, label="x", kind=kind, meaning="x")


def test_the_place_fields_and_the_dates_come_as_whole_groups():
    keys = [entry["key"] for entry in FIELDS]
    for dropped in ("county", "precise_location"):
        fields = [entry for entry in FIELDS if entry["key"] != dropped]
        with pytest.raises(ValidationError):
            declared_profile(fields=fields, optional_fields=[key for key in keys[1:] if key != dropped],
                not_on_label_fields=[])
    one_date = {"key": "date_visited_from", "label": "Date Visited From", "kind": "shared", "meaning": "x"}
    with pytest.raises(ValidationError):
        declared_profile(fields=[*FIELDS, one_date], optional_fields=[*keys[1:], "date_visited_from"])


def test_only_a_declared_profile_carries_declared_rules():
    definition = insects().model_dump(mode="json")
    for extra in ({"collection_name": "Insects"}, {"not_on_label_fields": ["county"]},
            {"catalogue_number": {"field": "fmnh_ins_number", "bare": True, "min_digits": 5, "max_digits": 9}}):
        with pytest.raises(ValidationError):
            cp.CollectionProfile.model_validate({**definition, **extra})


FOSSIL = cp.CatalogueNumberRule(field="catalogue_number", prefixes=("PE", "P", "UC"), prefix_after=True,
    min_digits=3, max_digits=6)
BARE = cp.CatalogueNumberRule(field="catalogue_number", bare=True, min_digits=5, max_digits=7)


@pytest.mark.parametrize(("rule", "literal", "number"), [
    (FOSSIL, "PE 56476", "PE 56476"), (FOSSIL, "PE55115", "PE 55115"), (FOSSIL, "pe 56476", "PE 56476"),
    (FOSSIL, "P 20874", "P 20874"), (FOSSIL, "P10018", "P 10018"), (FOSSIL, "P. 20874", "P 20874"),
    (FOSSIL, "UC 18218", "UC 18218"), (FOSSIL, "U.C. 18885", "UC 18885"), (FOSSIL, "56649 UC", "UC 56649"),
    (FOSSIL, "39129 U.C.", "UC 39129"), (FOSSIL, "UC4350", "UC 4350"), (FOSSIL, "FMNH PE 55115", "PE 55115"),
    (FOSSIL, " PE 00712 ", "PE 00712"),
    (FOSSIL, "14282", None), (FOSSIL, "FMNH 14282", None), (FOSSIL, "PE P 20874", None), (FOSSIL, "PE 12", None),
    (FOSSIL, "PE 1234567", None), (FOSSIL, "PE 56476a", None), (FOSSIL, "PE\n56476", None),
    (FOSSIL, "PEX 56476", None), (FOSSIL, "P E 56476", None), (FOSSIL, "FMNH INS 105526", None),
    (FOSSIL, "uncatalogued", None), (FOSSIL, "", None), (FOSSIL, "PE", None), (FOSSIL, "PE 5647٦", None),
    (FOSSIL, "ſ 56476", None),  # a long s is no letter of a series
    (BARE, "394548", "394548"), (BARE, "FMNH 21370", "21370"), (BARE, "FMNH21370", "21370"), (BARE, "051966", "051966"),
    (BARE, "11,487", None), (BARE, "2/361", None), (BARE, "183446/2", None), (BARE, "-22066-", None),
    (BARE, "81.5.1.3263", None), (BARE, "MAC 67.113", None), (BARE, "1946", None), (BARE, "12345678", None),
    (BARE, "PE 56476", None), (BARE, "not cataloged", None), (BARE, "٣٩٤٥٤٨", None),
])
def test_a_catalogue_number_is_one_whole_number_of_its_rules_form(rule, literal, number):
    assert rule.read(literal) == number


def test_the_validator_and_its_check_follow_the_rule_when_given_one():
    source = "Pal. Col. No. PE 56476\nFormation: Mazon Creek"
    result = catalog_number_validator("PE 56476", source_text=source, rule=FOSSIL)
    assert (result.tool, result.tool_version, result.outcome) == (
        "catalog_number_validator", "catalogue-number-rule-v1", LookupStatus.SUCCESS)
    assert result.parsed == {"catalog_number": "PE 56476"}
    assert catalog_number_validator("56476", source_text=source, rule=FOSSIL).outcome == LookupStatus.NO_MATCH
    absent = catalog_number_validator("PE 99999", source_text=source, rule=FOSSIL)
    assert (absent.outcome, absent.warnings) == (LookupStatus.POLICY, ["literal_not_in_source"])
    check = checks.check_catalog_number("PE 56476", reading_texts=[source], rule=FOSSIL)
    assert (check.status, check.catalog_number) == (LookupStatus.SUCCESS, "PE 56476")
    assert checks.check_catalog_number("PE 99999", reading_texts=[source], rule=FOSSIL).status == LookupStatus.POLICY
    # With no rule, the insect form decides as before.
    assert catalog_number_validator("PE 56476", source_text=source).outcome == LookupStatus.NO_MATCH
    insect = catalog_number_validator("FMNH INS 105526", source_text="FMNH INS 105526")
    assert (insect.tool_version, insect.parsed) == ("catalog-number-v1", {"catalog_number": "105526"})
    assert catalog_number_validator("FMNH INS 105526", source_text="FMNH INS 105526", rule=FOSSIL).outcome == (
        LookupStatus.NO_MATCH)


def test_the_insect_profiles_tools_and_lists_are_the_modules_own():
    profile = insects()
    for key in MANDATORY:
        assert contracts.field_tools(profile, key) == contracts.FIELD_TOOLS[key]
    assert contracts.field_tools(profile, "no_such_field") == ()
    assert contracts.catalogue_field(profile) == "fmnh_ins_number"
    assert contracts.not_on_label(profile) == contracts.not_on_label_fields(profile.id, profile.version)
    variant = insects({"SPECIMEN_NVIDIA_STAGES": "readers"})
    assert contracts.not_on_label(variant) == contracts.not_on_label(profile) != frozenset()


def test_a_declared_profiles_tools_follow_each_fields_kind():
    profile = declared_profile()
    assert contracts.catalogue_field(profile) == "catalogue_number"
    assert contracts.field_tools(profile, "catalogue_number") == ("catalog_number_validator",)
    assert contracts.field_tools(profile, "name") == contracts.field_tools(profile, "horizon") == ()
    for key in ("country", "province_state", "county", "city", "precise_location", "collectors"):
        assert contracts.field_tools(profile, key) == contracts.FIELD_TOOLS[key]
    for key in ("taxon", "fmnh_ins_number", "habitat", "no_such_field"):
        with pytest.raises(KeyError):
            contracts.field_tools(profile, key)
    fields = [dict(entry, sources=["mindat", "tgn"]) if entry["key"] in ("name", "country") else entry
        for entry in FIELDS]
    with pytest.raises(ValueError):
        declared_profile(fields=fields)
    # Pin the helper's ordered union independently of schema admission: these
    # formerly valid sources are now refused (unready, unknown, or non-text).
    extended = profile.model_copy(update={"fields": tuple(
        profile.field_spec(entry["key"]).model_copy(update={"sources": tuple(entry.get("sources", ()))})
        for entry in fields)})
    assert contracts.field_tools(extended, "name") == ("mindat", "tgn")
    assert contracts.field_tools(extended, "country") == ("tgn", "wikidata", "nga", "mindat")


def test_a_declared_profiles_not_on_label_list_is_its_own_and_never_a_field_that_must_be_read():
    profile = declared_profile()
    assert contracts.not_on_label(profile) == {"horizon", "specimen_count", "county", "city", "precise_location"}
    wide = declared_profile(not_on_label_fields=["horizon", "country", "collectors"])
    assert contracts.not_on_label(wide) == {"horizon"}


INSECT_WORDS = ("insect", "slide", "fmnh_ins_number", "identified_by_irn", "taxon", "habitat", "elevation", "host")


def test_a_declared_profiles_ontology_text_holds_its_fields_and_nothing_of_insect_slides():
    profile = declared_profile()
    text = ontology.render_profile(profile.fields)
    assert text.startswith("Specimen ontology, version ")
    assert f"The profile's {len(profile.fields)} fields" in text
    for entry in profile.fields:
        assert f"- {entry.key} ({entry.label}): " in text
        assert all(f'"{heading}"' in text for heading in entry.headings)
    assert not [word for word in INSECT_WORDS if word in text.casefold()]
    assert '"leg.", "coll.", "Coll.": collected by, marking the collectors [collectors].' in text
    assert '"?": the value before it is uncertain as written [no field].' in text
    # A notation keeps only the profile's keys; one that names none of them is left out.
    assert "date_visited_from" not in text and "LEWIS COLLECTION" not in text
    assert ontology.render_profile(profile.fields) == text
    with pytest.raises(ontology.OntologyError):
        ontology.render_profile(())
    with pytest.raises(ontology.OntologyError):
        ontology.render_profile((profile.fields[0], profile.fields[0]))


def test_the_rules_a_declared_profile_receives_name_no_field_or_one_of_its_own():
    profile = declared_profile()
    keys = [entry.key for entry in profile.fields]
    table = ontology.ontology()
    for model in ("reader", "first_pass", "organiser"):
        text = ontology.render_instructions(model, keys=keys)
        whole = ontology.render_instructions(model)
        kept = [line for line in text.splitlines()[1:]]
        assert kept and set(kept) < set(whole.splitlines())
        for rule in table.rules:
            line = "- " + (rule.instruction if rule.instruction.endswith((".", "?", "!")) else rule.instruction + ".")
            applies = (model == "organiser" or rule.reading) and (not rule.fields or set(rule.fields) & set(keys))
            assert (line in kept) == bool(applies), (model, rule.id)
        assert not [word for word in ("insecta", "host", "genus") if word in text.casefold()]
    assert ontology.render_instructions("expert", "country", keys=keys) == ontology.render_instructions(
        "expert", "country")
    assert ontology.render_instructions("expert", "name", keys=keys) == ""
    with pytest.raises(ontology.OntologyError):
        ontology.render_instructions("expert", "taxon", keys=keys)
    # With no keys the texts are the insect profile's, as before.
    assert ontology.render_instructions("organiser") == ontology.render_instructions("organiser", keys=None)


def test_the_nine_collections_profiles_are_published_active_and_each_serves_its_own_collection():
    # Owner, 2026-12-03: "We already have support on UI with dropdowns etc. you can enable it for my account as I
    # am the only one testing and using it". Owner, 2026-12-04: "They should be in storage and collections from it
    # on Google cloud and be live under the collections in my user account".
    registry = published()
    profiles = declared()
    assert sorted(p.collection_id for p in profiles) == sorted([
        "amphibians-and-reptiles", "birds", "fishes", "fossil-invertebrates", "fossil-vertebrates", "geology",
        "invertebrate-zoology", "mammals", "paleobotany"])
    # One mapping per collection: Insects first and unchanged, then each new profile on its own collection.
    assert [(m.collection_id, m.profile_id, m.profile_version) for m in registry.mappings] == [
        ("insects", "zoology_insects_slides", "1.0.0")] + [(p.collection_id, p.id, "0.1.0") for p in profiles]
    base = insects()
    for profile in profiles:
        assert (profile.state, profile.version) == ("active", "0.1.0")
        # The number and the name: a record whose name did not settle waits for a person.
        assert profile.mandatory_fields == (profile.catalogue_number.field, "name") == ("catalogue_number", "name")
        selected = registry.resolve(profile.collection_id)
        assert (selected.status, selected.reason, selected.profile) == (
            "selected", "explicit_versioned_mapping", profile)
        # The one program allowance and ledger, and the insect profile's routes and limits. The
        # one setting they add is the labels' upright turn (upright.py), which the insect
        # profile leaves off.
        assert profile.processing.upright == cp.UprightRule(route="handwriting-qwen", max_regions=6)
        assert base.processing.upright is None
        assert profile.processing.model_copy(update={"upright": None}) == base.processing
        assert profile.processing.program_allowance.ledger_collection == "insects"
        assert (profile.model_routes, profile.first_pass_route, profile.harness_route) == (
            base.model_routes, base.first_pass_route, base.harness_route)
        # HEIC since #481 and MPO since #483: intake decodes them and segmentation reads the
        # decoded PNG. The insect profile keeps what it had.
        assert profile.allowed_input_formats == ("JPEG", "PNG", "HEIC", "MPO")
        assert base.allowed_input_formats == ("JPEG", "PNG")
        assert profile.date_rules.two_digit_year_century is None
        text = ontology.render_profile(profile.fields)
        assert not [word for word in ("insect", "slide", "fmnh_ins_number", "identified_by_irn") if word in text.casefold()], (
                profile.id)
    assert registry.resolve("insects").profile == base


def test_each_geology_collection_is_served_by_its_own_profile_not_the_department_s():
    # Economic Geology and Meteorites has no node of its own and sits on the Geology department. A collection
    # without a mapping uses its nearest mapped ancestor's, so each Geology collection carries its own.
    registry = published()
    assert registry.resolve("geology").profile.id == "geology_economic_geology_meteorites_labels"
    own = {"fossil-invertebrates": "geology_fossil_invertebrates_labels",
           "fossil-vertebrates": "geology_fossil_vertebrates_labels", "paleobotany": "geology_paleobotany_labels"}
    for node in registry.nodes:
        if node.parent_id == "geology":
            assert registry.resolve(node.id).profile.id == own[node.id]
    without = registry.model_copy(update={
        "mappings": tuple(m for m in registry.mappings if m.collection_id != "paleobotany")})
    assert without.resolve("paleobotany").profile.id == "geology_economic_geology_meteorites_labels"


def test_no_other_collection_is_served_and_insects_is_untouched():
    registry = published()
    mapped = {m.collection_id for m in registry.mappings}
    for node in registry.nodes:
        if node.id not in mapped:
            # The departments Zoology, Botany and Anthropology and every Botany collection: no profile.
            assert (registry.resolve(node.id).status, registry.resolve(node.id).reason) == (
                "review", "missing_mapping"), node.id
    assert sorted(node.id for node in registry.nodes if node.id not in mapped) == [
        "anthropology", "botany", "bryophytes", "fungi", "lichens", "pteridophytes", "seed-plants", "zoology"]
    selected = registry.resolve("insects")
    assert (selected.profile.id, selected.profile.version, selected.profile.state) == (
        "zoology_insects_slides", "1.0.0", "active")
    assert not selected.profile.declares_fields


def test_the_preview_registry_changes_nothing_once_every_profile_is_mapped():
    """It exists for a profile still in testing (local measurement only); none is left."""
    registry = published()
    assert not [p for p in registry.profiles if p.state == "testing"]
    assert cp.preview_registry(registry) == registry
    testing = registry.model_copy(update={
        "profiles": tuple(p.model_copy(update={"state": "testing"}) if p.collection_id == "birds" else p
                          for p in registry.profiles),
        "mappings": tuple(m for m in registry.mappings if m.collection_id != "birds")})
    assert testing.resolve("birds").status == "review"
    selected = cp.preview_registry(testing).resolve("birds")
    assert selected.status == "selected" and selected.profile == registry.resolve("birds").profile


@pytest.mark.parametrize(("profile_id", "accepted", "refused"), [
    ("geology_fossil_invertebrates_labels", ["PE 56476", "P 20874", "U.C. 18885", "56649 UC", "FMNH PE 55115"],
        ["14282", "PE P 20874"]),
    ("geology_paleobotany_labels", ["PP 15418", "PP45842", "P30868"], ["15418", "UP 123"]),
    ("geology_fossil_vertebrates_labels", ["P 26247", "PM 36007", "PF 5352", "UR 2775", "PA 319", "PR 2394"],
        ["26249"]),
    ("geology_economic_geology_meteorites_labels", ["E 20795", "ME 1463", "ME 48"], ["48", "E 7"]),
    ("zoology_birds_labels", ["394548"], ["11,487", "2/361", "81.5.1.3263", "F·M 140178", "361"]),
    ("zoology_fishes_labels", ["123456"], ["uncatalogued", "MAC 67.113"]),
    ("zoology_amphibians_reptiles_labels", ["251836"], ["not cataloged", "-22066-"]),
    ("zoology_invertebrates_labels", ["150186", "FMNH 21370"], ["183446/2", "ADP # 274.00"]),
    ("zoology_mammals_labels", ["51966"], ["1921"]),
])
def test_each_collections_rule_reads_the_forms_its_labels_write(profile_id, accepted, refused):
    """The forms are the label inventory's (collections-program/label-inventory.md); a form a rule does
    not read leaves the record for a person."""
    [profile] = [p for p in declared() if p.id == profile_id]
    assert all(profile.catalogue_number.read(literal) for literal in accepted)
    assert not any(profile.catalogue_number.read(literal) for literal in refused)


def test_the_published_file_keeps_the_insect_entry_first_and_whole():
    content = json.loads(cp.PUBLISHED_PROFILES.read_text(encoding="utf-8"))
    assert content["profiles"][0]["id"] == "zoology_insects_slides"
    assert at_the_pinned_allowance(cp.CollectionProfile.model_validate(content["profiles"][0])).digest == INSECTS_DIGEST


def test_no_published_experts_instructions_speak_of_insect_slides_or_an_insect_only_field():
    """Every field's whole instructions, for every published profile that declares its fields. A heading a
    label prints is quoted where it is listed ("Taxon:"); outside the quotes no insect wording and no
    insect-only field's key stands."""
    import re

    from specimen_digitization.field_research.prompts import instructions

    checked = 0
    for profile in declared():
        for entry in profile.fields:
            text = instructions(entry.key, profile)
            assert text == instructions(entry.key, profile)
            assert f"ONE field of a {profile.specimen_term}'s labels" in text
            assert f"Field: {entry.label} ({entry.key})" in text or entry.kind == "shared"
            unquoted = re.sub(r'"[^"\n]*"', "", text.casefold())
            found = [word for word in ("insect", "slide", "lewis") if word in unquoted]
            found += [key for key in cp.INSECT_ONLY_FIELD_KEYS if re.search(rf"\b{key}\b", unquoted)]
            assert not found, (profile.id, entry.key, found)
            checked += 1
    assert checked == sum(len(profile.fields) for profile in declared()) > 90


def test_an_insects_record_takes_another_collection_s_profile_only_when_a_person_selects_it():
    """Nine more nodes now resolve for the review screen's classification correction (the API's
    `/classification`; tests/test_collection_runtime.py shows what it does): a reviewer's own
    act, with a reason, on a record that stays in its collection. Nothing else chooses another
    collection's profile for a record: its run is queued with its own collection as the
    selection (lane.queue), and a classifier's answer selects nothing without a person."""
    from specimen_digitization.application.classification import (
        Candidate, ClassificationResult, ManualSelection, SelectionPolicy, select_profile)

    registry = published()
    policy = SelectionPolicy(version="explicit-selection-v1")  # collection_runtime.classify_and_select
    sha = "0" * 64
    blocked = ClassificationResult(status="blocked", input_sha256=sha, reason="approved_classifier_route_missing",
        adapter_version="classifier-contract-v1")
    sure = ClassificationResult(status="completed", input_sha256=sha, reason="a model's answer",
        adapter_version="a", route_id="r", model_version="m", prompt_version="p", raw_response_ref="ref",
        calibration_version="c", candidates=(Candidate(collection_id="birds", score=1, reasons=("a bird",)),))
    for result in (blocked, sure):
        resolved = select_profile(result, registry, policy)
        assert (resolved.status, resolved.profile) == ("review", None)

    def chosen(collection_id):
        return select_profile(blocked, registry, policy,
            ManualSelection(collection_id=collection_id, actor_id="reviewer", reason="Intake collection"))

    assert chosen("insects").profile.id == "zoology_insects_slides"
    assert chosen("birds").profile.id == "zoology_birds_labels"
    assert (chosen("seed-plants").status, chosen("seed-plants").reason) == ("review", "missing_mapping")
