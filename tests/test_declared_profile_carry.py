"""Declared ordinary field decisions survive proved fresh-run transitions."""

import pytest
from declared_profile_support import declared_profile
from test_human_field_carry import CarryCase
from test_review_projection_provenance import save

from specimen_digitization.application.domain import FieldValue
from specimen_digitization.application.human_field_carry import KEY, manifests, verify
from specimen_digitization.application.production import actor_uid
from specimen_digitization.application.review_summary import (
    project_fields,
    review_summary,
)


def test_declared_human_decision_is_carried_proved_and_counted(tmp_path):
    token = actor_uid.set("B")
    try:
        case = CarryCase(tmp_path)
        value = case.current.model_copy(deep=True)
        profile = declared_profile().model_copy(update={"state": "active"})
        value.run.profile_snapshot = profile.model_dump(mode="json")
        value.run.profile = value.run.profile.model_copy(update={"id": profile.id, "version": profile.version,
            "mandatory_fields": profile.mandatory_fields})
        value.run.fields = {key: FieldValue() for key in (*profile.mandatory_fields, *profile.optional_fields)}
        value.run.field_groups = {key: "mandatory" if key in profile.mandatory_fields else "optional"
            for key in value.run.fields}
        case.current = save(case.repo, value, "B", "bind-declared-profile")
        case.review("name", state="unknown", reason="The fossil name needs a person")
        proved = case.reprocess()
        assert set(proved.outcomes) == {"name"}
        assert set(manifests(case.current)) == {"name"}
        assert case.current.run.fields["name"].reason == "The fossil name needs a person"
        assert set(verify(case.repo, case.current, case.blobs).outcomes) == {"name"}
        projected = project_fields({key: field.model_dump(mode="json") for key, field in case.current.run.fields.items()})
        assert review_summary(projected, ["preserved_human_decision:name"])["review"] >= 1
        # Neither an insect key nor an undeclared name can be installed as a declared carry.
        forged = case.current.model_copy(deep=True)
        forged.run.dependencies[KEY]["habitat"] = forged.run.dependencies[KEY]["name"]
        with pytest.raises(ValueError, match="preserved_human_field_provenance_unavailable"):
            manifests(forged)
    finally:
        actor_uid.reset(token)
