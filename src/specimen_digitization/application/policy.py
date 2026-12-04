"""Deterministic, abstaining Insects disposition policy."""

from datetime import date
from decimal import Decimal, InvalidOperation

from .domain import Disposition, OPERATIONAL, Run, ValueState
from .field_validators import CATALOG

PLACEHOLDERS = {
    "unknown",
    "unreadable",
    "not present",
    "not applicable",
    "n/a",
    "na",
    "none",
    "null",
    "?",
    "tbd",
    "[unreadable]",
}


# The determiner's EMu person record: no label writes it (the parties authority gives it).
EMU_IRN = "identified_by_irn"


def checked_fields(run) -> tuple[str, ...]:
    """The fields read off the labels and checked, in the bound profile's order: every mandatory
    field, and every optional one but the determiner's EMu IRN, which no label writes
    (Run.field_groups); a run with no bound groups, its profile's mandatory fields. Whether a
    field's doubt holds the record is field_research.step.split_reasons' decision, not this
    list's. Until the profile made only the catalogue number mandatory (2026-11-18, plan WP K1)
    this list was the mandatory set, in the same order."""
    from ..field_research.step import declared_profile_of, field_keys

    profile = declared_profile_of(run)
    if profile is not None:
        return field_keys(profile)
    groups = getattr(run, "field_groups", None) or {}
    keys = tuple(key for key, group in groups.items() if group == "mandatory" or key != EMU_IRN)
    return keys or tuple(run.profile.mandatory_fields)


def evaluate(run: Run) -> list[str]:
    from ..field_research.step import declared_profile_of

    profile = declared_profile_of(run)
    failures = []
    for label in run.label_language_handling.get("labels", []):
        if label.get("review_required") and not run.human_approved:
            failures.extend(
                reason + ":" + label["region_id"] for reason in label["reasons"]
            )
    if not run.profile.institutional_policy_approved:
        failures.append("institutional_policy_unapproved")
    if not run.profile.semantics_confirmed:
        failures.append("mandatory_semantics_unconfirmed")
    if not run.coverage_confirmed or not run.regions:
        failures.append("label_coverage_unconfirmed")
    for region in run.regions:
        observations = [o for o in run.observations if o.region_id == region.id]
        if (
            len({o.route_id for o in observations}) < 2
            or len({o.model_id for o in observations}) < 2
        ):
            failures.append(f"independent_observations_missing:{region.id}")
        if any(not o.raw_ref or not o.raw_sha256 for o in observations):
            failures.append(f"raw_provenance_missing:{region.id}")
        transcripts = [t for t in run.transcripts if t.region_id == region.id]
        if not transcripts or any(not t.resolved or not t.text for t in transcripts):
            failures.append(f"unresolved_transcription:{region.id}")
    evidence = {e.id: e for e in run.evidence}
    region_ids = {r.id for r in run.regions}
    observation_ids = {o.id for o in run.observations}
    for e in run.evidence:
        if e.kind == "literal" and (
            e.region_id not in region_ids
            or not any(
                r.id == e.region_id and r.asset_id == e.asset_id for r in run.regions
            )
            or not e.observation_ids
            or any(o not in observation_ids for o in e.observation_ids)
        ):
            failures.append(f"evidence_lineage_invalid:{e.id}")
    for key in checked_fields(run):
        field = run.fields.get(key)
        if (
            not field
            or field.state != ValueState.SUPPORTED
            or not field.literal
            or not field.literal.strip()
            or field.literal.strip().casefold() in PLACEHOLDERS
        ):
            failures.append(f"mandatory_unresolved:{key}")
            continue
        if not field.evidence_ids or any(e not in evidence for e in field.evidence_ids):
            failures.append(f"evidence_missing:{key}")
        elif not any(field.literal in evidence[e].excerpt for e in field.evidence_ids):
            failures.append(f"evidence_does_not_support_value:{key}")
        elif not any(
            evidence[e].region_id in {r.id for r in run.regions}
            for e in field.evidence_ids
        ):
            failures.append(f"pixel_lineage_missing:{key}")
        for layer, value in (
            ("parsed", field.parsed),
            ("normalized", field.normalized),
            ("authority_id", field.authority_id),
        ):
            if (
                value
                and value != field.literal
                and not any(
                    e in evidence
                    and evidence[e].kind
                    in {"authority", "authority_selection", "derived"}
                    and value in evidence[e].excerpt
                    for e in field.evidence_ids
                )
            ):
                failures.append(f"unsupported_{layer}:{key}")
    for unit in ("m", "ft"):
        if profile is not None and not any(f"elevation_{end}_{unit}" in run.fields for end in ("from", "to")):
            continue
        try:
            lower = Decimal(run.fields[f"elevation_from_{unit}"].literal or "")
            upper = Decimal(run.fields[f"elevation_to_{unit}"].literal or "")
            if not lower.is_finite() or not upper.is_finite() or lower > upper:
                failures.append(f"elevation_range:{unit}")
        except (InvalidOperation, KeyError):
            failures.append(f"elevation_invalid:{unit}")
    for end in ("from", "to"):
        try:
            m = Decimal(run.fields[f"elevation_{end}_m"].literal or "")
            ft = Decimal(run.fields[f"elevation_{end}_ft"].literal or "")
            if (
                not m.is_finite()
                or not ft.is_finite()
                or abs(m * Decimal("3.28084") - ft) > Decimal("1")
            ):
                failures.append(f"elevation_units_conflict:{end}")
        except (InvalidOperation, KeyError):
            pass
    if profile is not None:
        dates = {}
        try:
            for key in ("date_visited_from", "date_visited_to"):
                field = run.fields.get(key)
                if field is not None and field.literal:
                    dates[key] = date.fromisoformat(field.literal)
        except ValueError:
            failures.append("date_precision_requires_review")
        if ("date_visited_from" in dates and "date_visited_to" in dates
                and dates["date_visited_from"] > dates["date_visited_to"]):
            failures.append("date_order")
    else:
        try:
            start = date.fromisoformat(run.fields["date_visited_from"].literal or "")
            end = date.fromisoformat(run.fields["date_visited_to"].literal or "")
            identified = date.fromisoformat(run.fields["date_identified"].literal or "")
            if start > end or identified < start or identified > date.today():
                failures.append("date_order")
        except (ValueError, KeyError):
            failures.append("date_precision_requires_review")
    # A catalog number as the slides print it, by the catalog_number_validator tool's
    # grammar (HARNESS.md section 8): an optional FMNH INS prefix, then 5 to 9 digits.
    if profile is not None:
        from ..field_research.contracts import catalogue_field

        identifier = run.fields.get(catalogue_field(profile))
        expected = profile.catalogue_number.read(identifier.literal or "") if identifier is not None else None
        if (expected is None or (identifier.normalized or identifier.parsed or identifier.literal) != expected):
            failures.append(f"identifier_format:{catalogue_field(profile)}")
    else:
        if not CATALOG.fullmatch(
            (
                run.fields["fmnh_ins_number"].literal
                if "fmnh_ins_number" in run.fields
                else ""
            )
            or ""
        ):
            failures.append("identifier_format")
    if not run.human_approved:
        failures.append("human_approval_required")
    if profile is not None:
        return list(dict.fromkeys(failures))
    if not run.lookups:
        failures.append("taxonomy_lookup_missing")
    elif run.lookups[-1].status.value != "success":
        lookup = run.lookups[-1]
        taxon = run.fields.get("taxon")
        if (
            lookup.status.value != "ambiguous"
            or not taxon
            or not taxon.authority_id
            or not any(
                e.kind == "authority_selection"
                and e.source == lookup.id
                and e.locator == "candidate:" + taxon.authority_id
                and e.id in taxon.evidence_ids
                for e in run.evidence
            )
        ):
            failures.append("taxonomy_unresolved")
    return list(dict.fromkeys(failures))


def finalize(run: Run) -> None:
    from .lane import settle_approval

    settle_approval(run)
    run.disposition = None
    from .standing_holds import adopt_legacy, derived_holds

    adopt_legacy(run)
    if run.blocker or any(l.status in OPERATIONAL for l in run.lookups[-1:]):
        run.stage = "processing_blocked"
        run.reasons, run.open_reasons = [run.blocker or "lookup_operational_failure"], []
        return
    from ..field_research.step import label_attention, split_reasons

    # An optional field's doubt does not hold the record (field_research.step.split_reasons, the
    # same rule as field research's finalize_fields): it is kept in open_reasons.
    run.reasons, run.open_reasons = split_reasons(run, evaluate(run), mandatory=run.profile.mandatory_fields)
    # The fields an open label doubt reaches, and a habitat step._over_lines names on a label whose
    # transcription is unresolved, as field research names them (step.label_attention);
    # and the holds derived from the run's state (application/standing_holds.py).
    run.open_reasons = [*run.open_reasons, *label_attention(run, run.open_reasons)]
    run.reasons = list(dict.fromkeys((*run.reasons, *derived_holds(run))))
    if (
        run.capability_reason
        and run.retry_eligibility
        and "capability_attempts_exhausted" in run.completed_steps
    ):
        run.disposition = Disposition.DEFERRED
        run.reasons, run.open_reasons = [run.capability_reason], []
    else:
        run.disposition = Disposition.REVIEW if run.reasons else Disposition.CLEARED
    run.stage = "finalized"
