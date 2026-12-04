"""Field attention counts, independent of clearance and record disposition.

Search projects only state and value presence from the current snapshot.
Legacy externalized graphs use a bounded verified compatibility read.
The frontend's field presentation uses these same rules for section counts.
"""

FIELD_REASONS = frozenset(
    {
        "mandatory_unresolved",
        "mandatory_evidence_unresolved",
        "evidence_missing",
        "evidence_does_not_support_value",
        "pixel_lineage_missing",
        "unsupported_parsed",
        "unsupported_normalized",
        "unsupported_authority_id",
        "literal_not_in_source_excerpt",
        "candidate_resolution_requires_review",
        "competing_mandatory_candidates",
        "raw_reading_grounding_unproved",
        "preserved_human_decision",
        # Plan WP K1: an optional field research could not finish; a field drawn from a label
        # whose doubt is open, or a habitat step._over_lines names on a label whose transcription is
        # unresolved (field_research.step.label_attention).
        "research_incomplete",
        "label_unsettled",
    }
)
# The record-level checks that name every date field the record has (plan WP K1; the app's
# blockers.fieldAttentionFor maps them the same way, pinned by tests/fixtures/field_attention.json).
DATE_CHECKS = frozenset({"date_order", "date_precision_requires_review"})
DATE_FIELDS = ("date_visited_from", "date_visited_to", "date_identified")
# Unicode White_Space plus BOM, matching Dart String.trim and both SQL projections.
DISPLAY_WHITESPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680"
    + "".join(chr(code) for code in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
REASON_FIELDS = {
    "identifier_format": "fmnh_ins_number",
    "taxonomy_unresolved": "taxon",
    "taxonomy_lookup_missing": "taxon",
    "identified_by_irn_identity_unproved": "identified_by_irn",
}
KNOWN_FIELDS = frozenset(
    {
        "fmnh_ins_number",
        "collection_code",
        "country",
        "province_state",
        "county",
        "city",
        "precise_location",
        "elevation_from_m",
        "elevation_to_m",
        "elevation_from_ft",
        "elevation_to_ft",
        "habitat",
        "collection_method",
        "date_visited_from",
        "date_visited_to",
        "collectors",
        "verbatim_dts",
        "taxon",
        "identified_by_irn",
        "date_identified",
    }
)


def project_fields(fields):
    """Project display value presence without treating raw readings as settled."""
    if not isinstance(fields, dict):
        return None
    return {
        key: (
            {
                "state": value.get("state"),
                "has_value": any(
                    isinstance(value.get(layer), str)
                    and value[layer].strip(DISPLAY_WHITESPACE)
                    for layer in ("normalized", "parsed", "literal")
                ),
            }
            if isinstance(value, dict)
            else None
        )
        for key, value in fields.items()
    }


def attention_fields(fields, reasons):
    """The fields that need attention: a field a reason names (FIELD_REASONS' `<code>:<field>`,
    `marked:<field>:...`, REASON_FIELDS, the elevation checks, DATE_CHECKS on every date field
    present), and a field whose state is not settled or that is supported with no value. The one
    mapping of reasons to fields; the app's field rows follow it (tests/fixtures/field_attention.json)."""
    attention = set()
    for code in reasons or []:
        if not isinstance(code, str):
            continue
        base, _, suffix = code.partition(":")
        field = REASON_FIELDS.get(code)
        if base in FIELD_REASONS or base == "identifier_format" and suffix:
            field = suffix
        elif base == "marked":
            # marked:<field>:<label>:<why> (field_research.step.marked_code): the field is
            # the first part after "marked:".
            field = suffix.partition(":")[0]
        elif base in {"elevation_invalid", "elevation_range"} and suffix in {"m", "ft"}:
            field = f"elevation_from_{suffix}"
        elif base == "elevation_units_conflict" and suffix in {"from", "to"}:
            field = f"elevation_{suffix}_m"
        elif code in DATE_CHECKS:
            attention.update(key for key in DATE_FIELDS if key in fields)
        if field in fields:
            attention.add(field)
    for key, value in fields.items():
        state, has_value = value.get("state"), value["has_value"]
        if state not in {"supported", "not_present", "not_applicable"} or (
            state == "supported" and not has_value
        ):
            attention.add(key)
    return attention


def _named(fields, reasons):
    """The fields a reason names, whatever their state (attention_fields with every state settled)."""
    return attention_fields({key: {"state": "supported", "has_value": True} for key in fields}, reasons)


def no_source_fields(fields, reasons):
    """The fields with no approved authority (field_research.contracts.NO_APPROVED_AUTHORITY: the
    Identified by IRN) that research left as it always does, unknown with no text in a value layer, and
    that no reason names: no label carries them and no source looks them up, so they need no one's
    attention. `fields` are projected (project_fields: state and text presence only), so an authority
    match without text is not seen here. The value field research writes for this field carries none
    (field_research.step, the branch that sets IRN_REASON); the app keeps such a field for review."""
    from specimen_digitization.field_research.contracts import NO_APPROVED_AUTHORITY

    named = _named(fields, reasons)
    return {
        key for key, value in fields.items()
        if key in NO_APPROVED_AUTHORITY and value.get("state") == "unknown" and not value["has_value"]
        and key not in named
    }


def review_summary(fields, reasons):
    """Return unknown for absent fields; count each materialized field once.

    Missing and review are separate, overlapping measures. A resolved absence
    is missing, but only needs review with an attached blocking reason. A
    not-applicable field is neither missing nor needing review without a reason.
    A supported field with a `marked:` reason needs review.
    Warning/info findings and record/label/processing reasons do not inflate
    field counts. Pending edits are handled locally by the field presentation.
    A field with no approved source that no reason names (no_source_fields) is
    not counted for review.
    """
    if not isinstance(fields, dict) or not fields:
        return None
    if any(
        not isinstance(value, dict)
        or type(value.get("has_value")) is not bool
        or (value.get("state") is not None and not isinstance(value["state"], str))
        for value in fields.values()
    ):
        return None
    attention = attention_fields(fields, reasons) - no_source_fields(fields, reasons)
    missing = 0
    for value in fields.values():
        state, has_value = value.get("state"), value["has_value"]
        if state != "not_applicable" and (state == "not_present" or not has_value):
            missing += 1
    return {"review": len(attention), "missing": missing}
