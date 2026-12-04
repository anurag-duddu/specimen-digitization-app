"""A profile that declares its own fields, for tests (collections program, 2026-12-03).

It is the published insect profile with another collection's fields in place of the
insect 20: a catalogue number with its own rule, three text fields and six shared keys.
No published profile is read for its values: a test that needs a published collection's
rule reads `collection_profiles.PUBLISHED_PROFILES`.
"""

from __future__ import annotations

import json

from specimen_digitization.application.collection_profiles import PUBLISHED_PROFILES, CollectionProfile

FIELDS = (
    {"key": "catalogue_number", "label": "Catalogue number", "kind": "identifier", "group": "ids",
     "meaning": "The number the museum catalogued the specimen under, with its series letters",
     "headings": ["No.", "Cat. No."]},
    {"key": "name", "label": "Name", "kind": "text", "group": "taxa",
     "meaning": "The name the label gives the specimen, exactly as written", "headings": ["Name"]},
    {"key": "horizon", "label": "Horizon", "kind": "text", "group": "collection",
     "meaning": "The formation, horizon or age the label writes, exactly as written",
     "headings": ["Horizon", "Formation"]},
    {"key": "specimen_count", "label": "Specimen count", "kind": "text", "group": "other",
     "meaning": "How many specimens the label says the lot holds, as written", "headings": ["No. of Specimens"]},
    {"key": "country", "label": "Country", "kind": "shared", "group": "collection",
     "meaning": "The country the specimen was collected in"},
    {"key": "province_state", "label": "Province/State", "kind": "shared", "group": "collection",
     "meaning": "The state, province or other first-level unit it was collected in"},
    {"key": "county", "label": "County", "kind": "shared", "group": "collection",
     "meaning": "The county or other second-level unit it was collected in"},
    {"key": "city", "label": "City", "kind": "shared", "group": "collection",
     "meaning": "The city or town it was collected in or nearest to"},
    {"key": "precise_location", "label": "Precise location", "kind": "shared", "group": "collection",
     "meaning": "The label's locality text, as written", "headings": ["Locality"]},
    {"key": "collectors", "label": "Collectors", "kind": "shared", "group": "collection",
     "meaning": "Who collected the specimen", "headings": ["Collector", "Coll."]},
)


def declared_profile(**changes) -> CollectionProfile:
    """The test profile; `changes` replace top-level keys of its definition."""
    [insects] = [entry for entry in json.loads(PUBLISHED_PROFILES.read_text(encoding="utf-8"))["profiles"]
        if entry["id"] == "zoology_insects_slides"]
    keys = [spec["key"] for spec in FIELDS]
    definition = {
        **insects,
        "id": "fossil_invertebrates_test",
        "version": "0.1.0",
        "collection_id": "fossil-invertebrates",
        "state": "testing",
        "schema_version": "fossil-invertebrates-labels-v1",
        "mandatory_fields": keys[:1],
        "optional_fields": keys[1:],
        "not_applicable_fields": [],
        "field_tools": {},
        "collection_name": "Fossil Invertebrates",
        "specimen_term": "fossil invertebrate specimen",
        "fields": list(FIELDS),
        "catalogue_number": {"field": "catalogue_number", "prefixes": ["PE", "P", "UC"], "prefix_after": True,
            "min_digits": 1, "max_digits": 7},
        "not_on_label_fields": ["horizon", "specimen_count", "county", "city", "precise_location"],
        **changes,
    }
    return CollectionProfile.model_validate(definition)
