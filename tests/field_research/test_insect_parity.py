"""An insect run before and after a profile could declare its own fields (collections program,
2026-12-03).

`snapshot` takes, for the published insect profile, everything the change threads a profile through:
the tasks field research builds (each field in order, with its group and the tools its expert may
call), the three pinned prompts, every expert's whole instructions and label, the fields that may
clear as not on the label, and, for every scenario of test_skeletal_disposition.SCENARIOS, what
finalize leaves: each field's value layers, each finding, the reasons that hold, the optional
fields' doubts and the disposition.

tests/fixtures/insect_parity.json is `snapshot` as origin/main d195250d gave it: this file was run
in a checkout of that commit, before the change (`python tests/field_research/test_insect_parity.py
<out.json>`). The test recomputes the snapshot on this code and compares it whole. The NVIDIA
readers variant of the profile is taken too: its routes differ and nothing else may.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from declared_profile_support import at_the_pinned_allowance
from test_skeletal_disposition import SCENARIOS, comparable, reasons, settled_under
from test_step import build_rig

from specimen_digitization.application.collection_profiles import published_registry
from specimen_digitization.application.production import pinned_prompt
from specimen_digitization.field_research.contracts import FIELD_TOOLS, not_on_label_fields
from specimen_digitization.field_research.prompts import FIELD_LABELS, instructions
from specimen_digitization.field_research.step import build_tasks
from specimen_digitization.prompts import PromptName

# The product's behaviour, second-opinion marks included (tests/conftest.py without_second_opinion_marks).
USES_SECOND_OPINION = True
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "insect_parity.json"
VARIANTS = {"published": {}, "nvidia-readers": {"SPECIMEN_NVIDIA_STAGES": "readers"}}


def sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def insect_profile(environ):
    """The published insect profile at the program allowance the fixture was taken at (USD 40):
    the allowance is part of the profile's digest, went to USD 50 on 2026-12-04, to USD 80
    on 2026-12-05 and to USD 105 on 2026-12-19, and is no part of what this snapshot is about."""
    profile = published_registry(environ=environ).profiles[0]
    assert profile.id == "zoology_insects_slides"
    return at_the_pinned_allowance(profile)


def snapshot(tmp_path: Path) -> dict:
    taken = {
        "instructions": {key: sha(instructions(key)) for key in FIELD_TOOLS},
        "labels": dict(FIELD_LABELS),
        "variants": {},
    }
    for name, environ in VARIANTS.items():
        profile = insect_profile(environ)
        rig = build_rig(tmp_path / name / "tasks", profile=profile)
        run = rig.specimen.run
        readings, tasks, context = build_tasks(run)
        prompts = {}
        for prompt in PromptName:
            pinned = pinned_prompt(run, prompt)
            prompts[prompt.value] = {**pinned, "text": sha(pinned["text"])}
        scenarios = {}
        for scenario, (build, _) in SCENARIOS.items():
            _, settled = settled_under(tmp_path / name / scenario, build, profile)
            fields, findings = comparable(settled)
            scenarios[scenario] = {
                "fields": fields,
                "findings": findings,
                "reasons": sorted(reasons(settled, settled.reasons)),
                "open_reasons": sorted(reasons(settled, settled.open_reasons)),
                "disposition": settled.disposition,
            }
        taken["variants"][name] = {
            "profile": [profile.id, profile.version, "sha256:" + profile.digest],
            "readings": [[reading.name, reading.input_source, reading.text] for reading in readings],
            "tasks": [[task.key, task.mandatory, list(task.tools), task.current.state, task.current.literal,
                [[c.reading, c.quote, c.literal] for c in task.candidates]] for task in tasks],
            "context": sorted(context),
            "not_on_label": sorted(not_on_label_fields(profile.id, profile.version)),
            "prompts": prompts,
            "scenarios": scenarios,
        }
    # Through JSON, as the fixture is stored: an enum is its value, a tuple a list.
    return json.loads(json.dumps(taken, sort_keys=True, default=str))


def test_an_insect_run_is_what_it_was_before_profiles_declared_fields(tmp_path):
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    taken = snapshot(tmp_path)
    assert set(taken) == set(expected["snapshot"])
    for part in ("instructions", "labels"):
        assert taken[part] == expected["snapshot"][part], part
    for name in VARIANTS:
        was, now = expected["snapshot"]["variants"][name], taken["variants"][name]
        assert set(now) == set(was)
        for part in was:
            if part != "scenarios":
                assert now[part] == was[part], (name, part)
        assert set(now["scenarios"]) == set(was["scenarios"]) == set(SCENARIOS)
        for scenario in SCENARIOS:
            assert now["scenarios"][scenario] == was["scenarios"][scenario], (name, scenario)


def test_the_snapshot_covers_every_field_and_scenario(tmp_path):
    """The fixture is no empty promise: it holds the 20 fields' tasks, tools and instructions, the
    three prompts and each scenario's 20 fields, for both variants."""
    stored = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert stored["commit"] == "d195250d"
    taken = stored["snapshot"]
    assert len(taken["instructions"]) == len(taken["labels"]) == 20
    for name in VARIANTS:
        variant = taken["variants"][name]
        assert len(variant["tasks"]) == 20 and len(variant["prompts"]) == 3
        assert all(len(scenario["fields"]) == 20 for scenario in variant["scenarios"].values())
        assert {scenario["disposition"] for scenario in variant["scenarios"].values()} == {"cleared", "needs_human_review"}
        assert any(scenario["reasons"] for scenario in variant["scenarios"].values())
    assert taken["variants"]["published"]["profile"][2] != taken["variants"]["nvidia-readers"]["profile"][2]


if __name__ == "__main__":
    import subprocess
    import tempfile

    commit = subprocess.run(["git", "rev-parse", "--short=8", "HEAD"], capture_output=True, text=True,
        check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as folder:
        taken = snapshot(Path(folder))
    Path(sys.argv[1]).write_text(json.dumps({"commit": commit, "snapshot": taken}, indent=1, sort_keys=True) + "\n",
        encoding="utf-8")
