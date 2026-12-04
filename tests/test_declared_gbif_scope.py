"""Explicit GBIF scope, with the insect adapter replayed against its base trace."""

import copy
import json
import re
from pathlib import Path

import httpx
import pytest
from test_taxonomy_tool import alternative, gbif, usage

from specimen_digitization.application.domain import LookupStatus
from specimen_digitization.application.lookup import (
    DEFAULT_GBIF_SCOPE,
    GbifScope,
    GbifTaxonomy,
)
from specimen_digitization.application.storage import LocalBlobs

BODIES = json.loads((Path(__file__).parent / "fixtures/gbif_wp15c_match_bodies.json").read_text())["bodies"]
BASE = json.loads((Path(__file__).parent / "fixtures/declared_gbif_default_trace.json").read_text())
ANIMAL = GbifScope("Animalia", None)
KINGDOM = [{"rank": "KINGDOM", "name": "Animalia"}]


def replay(tmp_path, name, body, **kwargs):
    requests = []

    def send(request):
        requests.append(str(request.url))
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        found = GbifTaxonomy(LocalBlobs(tmp_path), client, **kwargs).lookup(name)
    return requests, found


def trace(requests, found):
    body = found.model_dump(mode="json", exclude={"id", "retrieved_at", "raw_ref"})
    def tagged(value):
        if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
            return "sha256:" + value
        if isinstance(value, dict):
            return {key: tagged(item) for key, item in value.items()}
        if isinstance(value, list):
            return [tagged(item) for item in value]
        return value
    return {"requests": requests, "answer": tagged(body)}


@pytest.mark.parametrize("name", sorted(BODIES))
def test_default_scope_replays_the_existing_bodies_byte_for_byte(tmp_path, name):
    body = BODIES[name]["body"]
    implicit = trace(*replay(tmp_path / "implicit", name, body))
    explicit = trace(*replay(tmp_path / "explicit", name, body, scope=DEFAULT_GBIF_SCOPE))
    assert implicit == explicit == BASE[name]


@pytest.mark.parametrize("classification,expected", [
    (KINGDOM, "success"),
    ([{"rank": "CLASS", "name": "Aves"}], "ambiguous"),
    ([{"rank": "KINGDOM", "name": "Plantae"}], "ambiguous"),
    ([], "ambiguous"),
])
def test_kingdom_scope_requires_its_explicit_kingdom(tmp_path, classification, expected):
    requests, found = replay(tmp_path, "Aus bus", gbif("EXACT", usage("Aus bus", "SPECIES"),
                          classification=classification), scope=ANIMAL)
    assert found.status == expected
    assert "class=" not in requests[0] and "kingdom=Animalia" in requests[0]


@pytest.mark.parametrize("kingdom,expected", [("Animalia", "ambiguous"), (None, "ambiguous"), ("Plantae", "success")])
def test_kingdom_homonyms_in_or_without_kingdom_are_ambiguous(tmp_path, kingdom, expected):
    other = alternative("Aus bus Jones, 1900", "EXACT", "ACCEPTED", "K2",
                        classification=[{"rank": "KINGDOM", "name": kingdom}] if kingdom else [])
    _, found = replay(tmp_path, "Aus bus", gbif("EXACT", usage("Aus bus Smith, 1800", "SPECIES"),
                        alternatives=[other], classification=KINGDOM), scope=ANIMAL)
    assert found.status == expected


@pytest.mark.parametrize("classification,expected", [(KINGDOM, "success"), ([], "ambiguous")])
def test_synonym_uses_the_same_kingdom_boundary(tmp_path, classification, expected):
    body = gbif("EXACT", usage("Aus bus", "SPECIES", "SYNONYM"), classification=classification,
                accepted=usage("Cus dus", "SPECIES", key="K2"))
    _, found = replay(tmp_path, "Aus bus", body, scope=ANIMAL)
    assert found.status == expected


def test_the_older_harness_keeps_its_insect_request_and_its_pinned_bytes():
    """`research_harness/taxonomy.py` is part of the validator closure pinned in
    accepted_output.py: a scope parameter there would unqualify every stored proof."""
    from pathlib import Path
    from types import SimpleNamespace

    from specimen_digitization.research_harness import accepted_output
    from specimen_digitization.research_harness.taxonomy import gbif_query_params

    params = gbif_query_params(SimpleNamespace(fragments=[], scope="test"), SimpleNamespace(query_text="Aus bus"))
    assert (params["kingdom"], params["class"]) == ("Animalia", "Insecta")
    directory = Path(accepted_output.__file__).resolve().parent
    assert accepted_output.installed_validator_source_sha256(directory) == accepted_output.VALIDATOR_SOURCE_SHA256


def test_declared_worker_scope_reaches_verifier_and_is_reset(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from test_taxonomy_tool import transport

    from specimen_digitization.application.collection_profiles import GbifScopeRule
    from specimen_digitization.application.lookup import GBIF_SCOPE
    from specimen_digitization.field_research.declared_sources import DeclaredSources

    # Exercise the inherited verifier with real adapter decisions and fake HTTP.
    body = gbif("EXACT", usage("Aus bus", "SPECIES"), classification=KINGDOM)
    source = DeclaredSources(blobs=LocalBlobs(tmp_path), client=SimpleNamespace(),
                             gbif_scope=GbifScopeRule(kingdom="Animalia"))
    # The loop transport remains the production sender; only its I/O is replayed.
    async def run():
        async def send(request):
            with transport(copy.deepcopy(body)) as client:
                return client.send(request)
        source._send_taxonomy = send
        result = await source.lookup("gbif", "Aus bus", field_key="name")
        source.close()
        return result
    result = asyncio.run(run())
    assert result.status == LookupStatus.SUCCESS
    assert "class" not in result.taxonomy_lookup.query
    assert GBIF_SCOPE.get() == DEFAULT_GBIF_SCOPE


@pytest.mark.parametrize("fails", [False, True])
def test_declared_scope_is_reset_in_the_calling_thread_after_success_or_failure(tmp_path, monkeypatch, fails):
    from types import SimpleNamespace

    from specimen_digitization.application.collection_profiles import GbifScopeRule
    from specimen_digitization.application.lookup import GBIF_SCOPE
    from specimen_digitization.field_research.declared_sources import DeclaredSources
    from specimen_digitization.field_research.sources import ApprovedSources

    def verify(self, query, loop):
        assert GBIF_SCOPE.get() == ANIMAL
        if fails:
            raise RuntimeError("fixture failure")
        return "fixture answer"

    monkeypatch.setattr(ApprovedSources, "_verify", verify)
    source = DeclaredSources(blobs=LocalBlobs(tmp_path), client=SimpleNamespace(),
                             gbif_scope=GbifScopeRule(kingdom="Animalia"))
    if fails:
        with pytest.raises(RuntimeError, match="fixture failure"):
            source._verify("Aus bus", None)
    else:
        assert source._verify("Aus bus", None) == "fixture answer"
    assert GBIF_SCOPE.get() == DEFAULT_GBIF_SCOPE
