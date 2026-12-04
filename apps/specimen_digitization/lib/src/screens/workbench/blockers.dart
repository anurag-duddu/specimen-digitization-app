/// One list of everything that blocks clearance
/// (audit finding H6.3, severity 4; pass criterion 6.3).
///
/// Today a reviewer assembles this list from five places on every record:
/// validation findings, reason codes, the run blocker, phase findings and the
/// operational panel. This collects them once, in plain words, each with the
/// control that resolves it.
library;

import 'package:flutter/foundation.dart';

import '../../blocker_words.dart';
import '../../models.dart';
import '../../processing_wait.dart';
import '../../review_context.dart';
import '../../settlement_codes.dart';
import 'workbench_layout.dart';

/// Whether an issue belongs to a field, a label, or an operator's work.
enum ClearanceBlockerKind { field, label, processing, record }

/// One unmet gate, and where the reviewer goes to resolve it.
@immutable
class ClearanceBlocker {
  const ClearanceBlocker({
    required this.message,
    required this.segment,
    this.detail,
    this.fieldKey,
    this.regionId,
    this.kind = ClearanceBlockerKind.record,
    this.rawCode,
    this.diagnosticRuleId,
    this.isBlocking = true,
  });

  /// What is outstanding, as a sentence a reviewer can act on.
  final String message;

  /// Where the control that resolves it lives.
  final WorkbenchSegment segment;

  /// A plain-language next step. Internal codes belong in diagnostics.
  final String? detail;

  /// The field this belongs to, when it belongs to one.
  final String? fieldKey;

  /// The label region this belongs to, when it belongs to one.
  final String? regionId;

  final ClearanceBlockerKind kind;

  /// Retained for an optional diagnostic disclosure, never primary copy.
  final String? rawCode;

  /// The original validator identity, retained without displaying it as copy.
  final String? diagnosticRuleId;

  /// False for retained warning/info notes, which never block clearance.
  final bool isBlocking;

  bool get isOperational => kind == ClearanceBlockerKind.processing;
  bool get isTargeted => fieldKey != null || regionId != null;

  /// The anchor the evidence pane scrolls to.
  String? get anchor => fieldKey ?? regionId;
}

/// Everything that currently blocks clearance on [specimen].
///
/// Order is the order a reviewer works in: readings first, then fields, then
/// the operational state, because a run blocker is rarely theirs to fix.
List<ClearanceBlocker> blockersFor(Specimen specimen) {
  final List<ClearanceBlocker> blockers = <ClearanceBlocker>[];
  final Map<String, int> identities = <String, int>{};
  final Set<String> representedCodes = <String>{'human_approval_required'};
  final Json run = objectOf(specimen.data['run']);

  void add(ClearanceBlocker issue) {
    final String code =
        issue.rawCode ?? issue.diagnosticRuleId ?? issue.message;
    final int separator = code.indexOf(':');
    final String base = separator < 0 ? code : code.substring(0, separator);
    final String suffix = separator < 0 ? '' : code.substring(separator + 1);
    final bool knownTarget =
        (_fieldReasons.containsKey(base) && suffix == issue.fieldKey) ||
        ((base == 'unresolved_transcription' ||
                _labelReasons.containsKey(base)) &&
            suffix == issue.regionId);
    final String identity = <String>[
      knownTarget ? base : code,
      issue.fieldKey ?? '',
      issue.regionId ?? '',
      // Only recognized target suffixes are interchangeable with structured
      // targets. Unknown suffixes remain distinct even on the same field.
    ].join('|');
    final int? existing = identities[identity];
    if (existing == null) {
      identities[identity] = blockers.length;
      blockers.add(issue);
    } else if (issue.isOperational && !blockers[existing].isOperational) {
      blockers[existing] = issue;
    }
    if (issue.rawCode != null) representedCodes.add(issue.rawCode!);
  }

  // Record blocking is the server's: a transcription, finding or reason
  // blocks the record only when the server's `reason_codes` holds it. An
  // optional field's doubt (`open_reason_codes`) is field attention at most
  // (fieldAttentionFor).
  final Set<String> heldCodes = <String>{
    for (final Object? code
        in specimen.data['reason_codes'] as List? ?? const <Object?>[])
      code.toString(),
  };

  for (final Json t in objects(specimen.data['transcriptions'])) {
    if (t['resolved'] == true) continue;
    if (!heldCodes.contains(
      'unresolved_transcription:${textOf(t['region_id'], '')}',
    )) {
      continue;
    }
    final String region = _regionName(specimen, t['region_id']);
    final String? regionId = _matchingRegion(specimen, t['region_id']);
    add(
      ClearanceBlocker(
        // "Differ" only when the readings do (02 section 2.3). An unresolved
        // region whose readings agree still blocks clearance, because
        // clearance needs completed adjudication (CONTRACTS.md 239-240).
        message: readingsDiffer(t, specimen.observations)
            ? '${_countWord(distinctReadings(t, specimen.observations))} '
                  'readings differ for $region'
            : 'Transcription not resolved for $region',
        detail: 'Resolve the transcription, or record why it cannot be read',
        segment: WorkbenchSegment.readings,
        regionId: regionId,
        kind: regionId == null
            ? ClearanceBlockerKind.record
            : ClearanceBlockerKind.label,
        rawCode: 'unresolved_transcription:${textOf(t['region_id'], '')}',
      ),
    );
  }

  for (final Json f in specimen.findings) {
    if (_isContextualFinding(f)) continue;
    final String code = textOf(
      f['reason_code'] ?? f['code'],
      textOf(f['rule_id'], ''),
    );
    if (code == 'human_approval_required') continue;
    if (!heldCodes.contains(code)) continue;
    add(_issueFor(specimen, code, finding: f));
  }

  // Approval is the final action, not an additional issue to resolve before
  // that same action. Specific findings already explain their generic codes;
  // keep each field's finding while avoiding a second record-level copy.
  for (final Object? rawCode
      in specimen.data['reason_codes'] as List? ?? const <Object?>[]) {
    final String code = rawCode.toString();
    if (representedCodes.contains(code)) continue;
    add(_issueFor(specimen, code));
  }

  final String blocker = textOf(
    run['blocker'],
    textOf(specimen.data['blocker'], ''),
  );
  if (blocker.isNotEmpty && blocker != 'Not recorded') {
    add(_issueFor(specimen, blocker, processing: true));
  }

  return blockers;
}

/// The fields that need attention for a reason, whether it holds the record
/// (`reason_codes`) or is an optional field's doubt (`open_reason_codes`). Each reads exactly
/// as the same code does among the blockers, so a marked or open optional
/// value on a cleared record never shows as settled. A `marked:` code with a
/// reason this client does not know still needs attention, with generic words.
/// A date check names every date field the record has. Codes that name no
/// field (a label's doubt) are left out: they are about a label, not a field.
List<ClearanceBlocker> fieldAttentionFor(Specimen specimen) {
  const Set<String> dateChecks = <String>{
    'date_order',
    'date_precision_requires_review',
  };
  const List<String> dateFields = <String>[
    'date_visited_from',
    'date_visited_to',
    'date_identified',
  ];
  final List<ClearanceBlocker> attention = <ClearanceBlocker>[];
  // From whichever list holds the code: a held date check names its date
  // fields as an open one does (tests/fixtures/field_attention.json).
  for (final String code in <String>[
    for (final Object? held
        in specimen.data['reason_codes'] as List? ?? const <Object?>[])
      held.toString(),
    ...specimen.openReasonCodes,
  ]) {
    final ClearanceBlocker issue = _issueFor(specimen, code);
    if (issue.fieldKey != null) {
      attention.add(issue);
    } else if (dateChecks.contains(code)) {
      for (final String key in dateFields) {
        final String? field = _matchingField(specimen, key);
        if (field == null) continue;
        attention.add(
          ClearanceBlocker(
            message: issue.message,
            segment: issue.segment,
            detail: issue.detail,
            fieldKey: field,
            kind: ClearanceBlockerKind.field,
            rawCode: code,
          ),
        );
      }
    }
  }
  return attention;
}

bool _isContextualFinding(Json finding) =>
    const {'warning', 'info'}.contains(finding['severity']);

/// Retained field context that does not create a clearance or review gate.
/// The evidence disclosure displays these notes without increasing counts.
List<ClearanceBlocker> fieldNotesFor(Specimen specimen) => [
  for (final finding in specimen.findings)
    if (_isContextualFinding(finding))
      _issueFor(
        specimen,
        textOf(
          finding['reason_code'] ?? finding['code'],
          textOf(finding['rule_id'], ''),
        ),
        finding: finding,
      ),
].where((note) => note.fieldKey != null).toList();

const Map<String, String> _fieldReasons = <String, String>{
  'mandatory_unresolved': 'needs a supported value',
  'mandatory_evidence_unresolved': 'needs supporting evidence',
  'evidence_missing': 'needs supporting evidence',
  'evidence_does_not_support_value': 'does not match its supporting evidence',
  'pixel_lineage_missing': 'needs a link to the label source',
  'unsupported_parsed': 'has an interpretation without supporting evidence',
  'unsupported_normalized':
      'has a standardized value without supporting evidence',
  'unsupported_authority_id':
      'has an authority match without supporting evidence',
  'literal_not_in_source_excerpt': 'does not match its label source',
  'candidate_resolution_requires_review': 'has conflicting proposed values',
  'competing_mandatory_candidates': 'has conflicting proposed values',
  'raw_reading_grounding_unproved': 'cannot be traced to the label readings',
  'preserved_human_decision': 'has an earlier review decision to confirm',
  'research_incomplete': 'was not checked before research stopped',
  'label_unsettled': 'comes from a label that needs checking',
  markedCode: 'is marked for review',
};

/// The field a code names: its whole suffix, except a `cleared:` or
/// `marked:` code, whose field is the first part after the colon.
String _reasonField(String base, String suffix) =>
    base == clearedCode || base == markedCode
    ? settlementField(suffix)
    : suffix;

/// Why the catalog number waits for a person when the number read from the
/// label and the number in the slide's QR code differ
/// (`marked:fmnh_ins_number:<label>:barcode_differs`,
/// field_research/catalogue_code.py). The value read from the label stays.
const String barcodeDiffersWords =
    'The catalog number read from the label and the number in the slide\'s QR '
    'code differ. Compare them.';

/// Why a value waits for a person when an independent reading of the slide's
/// labels gives the field a different value, or none
/// (`marked:<field>:<label>:second_opinion_differs`,
/// field_research/second_opinion.py). The value shown stays as it was.
const String secondOpinionDiffersWords =
    'An independent reading of the labels gives a different value. Check '
    'this value against the image.';

/// Why a value waits for a person when the independent reading did not run,
/// so the value is not confirmed
/// (`marked:<field>:<label>:second_opinion_not_checked`).
const String secondOpinionNotCheckedWords =
    'The independent reading of the labels did not run, so this value is '
    'not confirmed. Check it against the image.';

/// Why a `marked:` code's label left its field for a person, by its `why`.
String _markedWhy(String why) => switch (why) {
  'text_only' =>
    'Only the readings back this value. The image and sources do not '
        'confirm it.',
  'conflict' =>
    'Another reading competes with this value. Check it against the image.',
  'barcode_differs' => barcodeDiffersWords,
  'second_opinion_differs' => secondOpinionDiffersWords,
  'second_opinion_not_checked' => secondOpinionNotCheckedWords,
  _ => 'Review the value and its supporting sources.',
};

/// The field note a `cleared:` or `marked:` finding reads as, naming the
/// label (its second part) when the record holds that label.
String _settlementNote(Specimen specimen, String base, String suffix) {
  final String? region = settlementLabel(specimen, suffix);
  final String where = region == null
      ? ''
      : ' on ${settlementLabelName(specimen, region)}';
  if (base == clearedCode) {
    return 'Confirmed$where by the image, a source or a person.';
  }
  final String? why = markedReasonWords(suffix);
  return why == null ? 'Marked$where for review.' : 'Marked$where: $why.';
}

/// Reasons about one label region (`<code>:<region id>`), worded after the
/// label's name.
const Map<String, String> _labelReasons = <String, String>{
  'independent_observations_missing': 'needs two independent readings',
  'raw_provenance_missing': 'has a reading with no saved evidence file',
};

/// What stopped one field's research, for the outages field research
/// records per field (`<code>:<field>`). A retry checks the field again.
const Map<String, String> _researchOutages = <String, String>{
  'lookup_operational_failure': 'an approved source could not be reached',
  'field_research_model_error': 'the model gave no usable answer',
  'field_research_timeout': 'field research ran out of time',
};

/// The run's own blocker for the field research outages above that have no
/// operator message. Settled fields are kept, so a retry checks the rest.
const Map<String, String> _researchStops = <String, String>{
  'field_research_model_error':
      'Field research stopped because the model gave no usable answer',
  'field_research_timeout':
      'Field research ran out of time before every field was checked',
  'field_research_given_up':
      'Field research stopped at a processing limit before every field was checked',
};

const Map<String, String> _operatorMessages = <String, String>{
  'institutional_policy_unapproved':
      'An administrator must approve the collection policy',
  'institutional_policy_not_approved':
      'An administrator must approve the collection policy',
  'mandatory_semantics_unconfirmed':
      'An administrator must confirm the required field rules',
  'field_semantics_unconfirmed':
      'An administrator must confirm the field rules',
  'worker_readiness_not_verified':
      'An operator must check that processing is ready',
  'external_outcome_unknown':
      'An operator must check the previous request before processing continues',
  'lookup_operational_failure':
      'An operator must restore the source lookup service',
  'storage_unavailable': 'An operator must restore access to specimen storage',
  'pilot_dispatch_reconciliation_required':
      'An operator must check the previous processing attempt',
  'evidence_integrity_failure':
      'An operator must check the retained evidence before processing continues',
  'field_research_price_unavailable':
      'An administrator must add a price for the field research model',
  'field_research_unconfigured':
      'An operator must finish setting up field research',
};

const Map<String, String> _recordMessages = <String, String>{
  'label_coverage_unconfirmed':
      'Check that every label in the photograph is included',
  'coverage_unconfirmed':
      'Check that every label in the photograph is included',
  'taxonomy_unresolved': 'The taxon needs a supported identification',
  'taxonomy_lookup_missing': 'The taxon needs an authority lookup',
  'lookup_evidence_missing': 'Source lookup evidence is missing',
  'date_precision_requires_review':
      'Check the collection and identification dates',
  'date_order': 'Check the order of the collection and identification dates',
  'identifier_format': 'Check the catalog number format',
  'pilot_risk_unmeasured': 'The review priority assessment is not available',
  'identified_by_irn_identity_unproved':
      'The identifier needs a confirmed EMu person record',
};

/// A compact issue summary for list responses that omit the detailed fields.
/// Names come from the same contract vocabulary as the review inspector, but
/// this summary never claims a navigation target that the payload did not send.
String reviewIssueSummary(String raw) {
  final code = raw.trim();
  final separator = code.indexOf(':');
  final base = separator < 0 ? code : code.substring(0, separator);
  final suffix = separator < 0 ? '' : code.substring(separator + 1);
  final target = _reasonField(base, suffix);
  final fieldName = contractFieldNames[target];
  final fieldReason = _fieldReasons[base];
  if (fieldName != null && fieldReason != null) {
    return _fieldReasonMessage(const Specimen({}), target, fieldReason);
  }
  if (_labelReasons[base] case final reason?) return 'A label $reason';
  if (base == 'unresolved_transcription') {
    return 'A label reading is unresolved';
  }
  if (_recordMessages[code] case final message?) return message;
  if (_operatorMessages[base] case final message?) return message;
  if (_researchStops[base] case final message?) return message;
  if (blockerWords(code) != null) return blockerLabel(code);
  return _humanMessage(code) ?? 'Review the recorded issue';
}

ClearanceBlocker _issueFor(
  Specimen specimen,
  String code, {
  Json finding = const <String, dynamic>{},
  bool processing = false,
}) {
  final int separator = code.indexOf(':');
  final String base = separator < 0 ? code : code.substring(0, separator);
  final String suffix = separator < 0 ? '' : code.substring(separator + 1);
  final String? explicitField = _nonempty(finding['field_key']);
  final String? explicitRegion = _matchingRegion(
    specimen,
    finding['region_id'],
  );
  String? field = explicitField;
  String? region = explicitRegion;
  String? message;
  String? detail;
  ClearanceBlockerKind kind = ClearanceBlockerKind.record;

  final String? operatorMessage = _operatorMessages[base];
  final String? outage = _researchOutages[base];
  final String? outageField = outage == null || suffix.isEmpty
      ? null
      : _namedField(specimen, suffix);
  final String? stop = _researchStops[base];
  // A blocker the client has words for by its exact code: a run whose
  // automatic retries ran out (read by its cause), or one stopped by a limit.
  // The cause is the operator's or the clock's to clear, so it stays with
  // processing, and it says what stopped the run in the words the processing
  // panel uses, never the code.
  final BlockerWords? words = blockerWords(code);
  final ProcessingWait? waiting = processingWaitFor(specimen);
  if (waiting != null && code == objectOf(specimen.data['run'])['blocker']) {
    // Processing is still outstanding, so keep the clearance gate without
    // telling a reviewer to reconcile an active intent or a scheduled retry.
    kind = ClearanceBlockerKind.processing;
    message = waiting.summary;
    detail = waiting.detail;
    field = null;
    region = null;
  } else if (words != null) {
    kind = ClearanceBlockerKind.processing;
    message = words.what;
    detail = words.next;
    field = null;
    region = null;
  } else if (outage != null && outageField != null) {
    // An outage is the operator's or the clock's to clear, never a field
    // edit, so it stays with processing; naming the field keeps one line per
    // field that was not checked.
    kind = ClearanceBlockerKind.processing;
    message = _fieldReasonMessage(
      specimen,
      outageField,
      'was not checked because $outage',
    );
    detail = 'Retry processing to check this field again.';
    field = null;
    region = null;
  } else if (stop != null) {
    kind = ClearanceBlockerKind.processing;
    message = stop;
    detail = 'Retry processing to check the remaining fields.';
    field = null;
    region = null;
  } else if (operatorMessage != null) {
    kind = ClearanceBlockerKind.processing;
    message = operatorMessage;
    detail =
        'Open processing details for the current state and permitted actions.';
    field = null;
    region = null;
  } else if (_fieldReasons.containsKey(base)) {
    final String target = _reasonField(base, suffix);
    final String? matched = _matchingField(specimen, target);
    // Explicit structured targets remain supported for older collections.
    // Conflicting structured and encoded targets are not safe to guess.
    if (target.isNotEmpty && explicitField != null && target != explicitField) {
      field = null;
    } else {
      field ??= matched;
    }
    if (field != null && base == markedCode) {
      // marked:<field>:<label>:<why>. A code naming another label or why
      // stays its own item: the identity in blockersFor keeps the full code.
      final List<String> parts = suffix.split(':');
      final String? label = parts.length > 1
          ? _matchingRegion(specimen, parts[1])
          : null;
      kind = ClearanceBlockerKind.field;
      // A sentence: the field row shows it as body text.
      message =
          '${_fieldReasonMessage(specimen, field, label == null ? _fieldReasons[base]! : '${_fieldReasons[base]!} on ${_regionName(specimen, label)}')}.';
      detail = _markedWhy(parts.length > 2 ? parts[2] : '');
    } else if (field != null) {
      kind = ClearanceBlockerKind.field;
      message = _fieldReasonMessage(specimen, field, _fieldReasons[base]!);
      detail = 'Review the value and its supporting sources.';
    }
  } else if (base == clearedCode) {
    // cleared:<field>:<label>, a note: its field from the code when the
    // finding names none, as for marked:.
    final String target = _reasonField(base, suffix);
    if (target.isNotEmpty && explicitField != null && target != explicitField) {
      field = null;
    } else {
      field ??= _matchingField(specimen, target);
    }
  } else if (base == 'unresolved_transcription') {
    region ??= _matchingRegion(specimen, suffix);
    if (region != null) {
      kind = ClearanceBlockerKind.label;
      message =
          'Transcription not resolved for ${_regionName(specimen, region)}';
      detail = 'Resolve the transcription, or record why it cannot be read';
    }
  } else if (_labelReasons[base] case final String reason) {
    region ??= _matchingRegion(specimen, suffix);
    message =
        '${region == null ? 'A label' : _regionName(specimen, region)} '
        '$reason';
    detail =
        'Check the label against its readings before approving the specimen.';
  } else if (_recordMessages.containsKey(code)) {
    message = _recordMessages[code];
    if (code == 'identifier_format') {
      field ??= _matchingField(specimen, 'fmnh_ins_number');
    } else if (code == 'taxonomy_unresolved' ||
        code == 'taxonomy_lookup_missing') {
      field ??= _matchingField(specimen, 'taxon');
    } else if (code == 'identified_by_irn_identity_unproved') {
      field ??= _matchingField(specimen, 'identified_by_irn');
    }
  } else if (base == 'identifier_format' && suffix.isNotEmpty) {
    // A profile that declares its own catalogue number names that field in
    // the code (identifier_format:<field>, field_research/step.py). It is
    // the same check, in the same words.
    message = _recordMessages[base];
    field ??= _matchingField(specimen, suffix);
  } else if ((base == 'elevation_invalid' || base == 'elevation_range') &&
      (suffix == 'm' || suffix == 'ft')) {
    message = 'Check the elevation range ($suffix)';
    detail =
        'Check both the minimum and maximum elevations against their sources.';
    field ??= _matchingField(specimen, 'elevation_from_$suffix');
  } else if (base == 'elevation_units_conflict' &&
      (suffix == 'from' || suffix == 'to')) {
    message = 'The elevation values in metres and feet do not agree';
    detail = 'Compare both units with the label and supporting sources.';
    field ??= _matchingField(specimen, 'elevation_${suffix}_m');
  }

  if (processing) {
    kind = ClearanceBlockerKind.processing;
    field = null;
    region = null;
    message ??= unnamedBlockerWords.what;
    detail ??=
        'Open processing details for the current state and permitted actions.';
  } else if (kind != ClearanceBlockerKind.processing) {
    kind = field != null
        ? ClearanceBlockerKind.field
        : region != null
        ? ClearanceBlockerKind.label
        : ClearanceBlockerKind.record;
    message ??= _humanMessage(finding['message']);
    message ??= field != null
        ? '${_fieldName(specimen, field)} needs review'
        : region != null
        ? '${_regionName(specimen, region)} needs review'
        : 'A specimen check needs review before approval';
    detail ??= field != null
        ? 'Review the value and its supporting sources.'
        : 'Review the recorded issue before approving the specimen.';
  }

  return ClearanceBlocker(
    message: _isContextualFinding(finding)
        ? _humanMessage(finding['message']) ??
              switch (base) {
                'transcript_literal' => 'Read from the label transcript',
                'near_spelling' => 'Matched using a close spelling',
                clearedCode ||
                markedCode => _settlementNote(specimen, base, suffix),
                _ => 'Recorded field note',
              }
        : message ?? 'A specimen check needs review before approval',
    detail: _isContextualFinding(finding) ? null : detail,
    segment: field != null || region == null
        ? WorkbenchSegment.fields
        : WorkbenchSegment.readings,
    fieldKey: field,
    regionId: region,
    kind: kind,
    rawCode: code.isEmpty ? null : code,
    diagnosticRuleId: _nonempty(finding['rule_id']),
    isBlocking: !_isContextualFinding(finding),
  );
}

String? _nonempty(Object? value) =>
    value is String && value.trim().isNotEmpty ? value : null;

/// [key] when it is one of the record's own fields, else null. The server
/// names a field by the same rule (`review_summary.attention_fields`), so a
/// reason reaches the fields a collection profile declares as it reaches the
/// 20 of the insect contract (tests/fixtures/field_attention.json).
String? _matchingField(Specimen specimen, String key) =>
    specimen.fields.any((Json field) => field['field_key'] == key) ? key : null;

String? _matchingRegion(Specimen specimen, Object? id) =>
    id is String &&
        specimen.regions.any((Json region) => region['region_id'] == id)
    ? id
    : null;

String _fieldName(Specimen specimen, String key) =>
    _knownFieldName(specimen, key) ?? 'This field';

String? _knownFieldName(Specimen specimen, String key) {
  final String? known = contractFieldNames[key];
  if (known != null) return known;
  for (final Json field in specimen.fields) {
    if (field['field_key'] != key) continue;
    final String? displayName = _humanMessage(field['display_name']);
    if (displayName != null) return displayName;
  }
  return null;
}

/// [key] when it names a field a reviewer would recognize, else null.
String? _namedField(Specimen specimen, String key) =>
    _knownFieldName(specimen, key) == null ? null : key;

String _fieldReasonMessage(Specimen specimen, String field, String reason) {
  final String verb = field == 'collectors'
      ? reason
            .replaceFirst(RegExp(r'^needs\b'), 'need')
            .replaceFirst(RegExp(r'^does\b'), 'do')
            .replaceFirst(RegExp(r'^has\b'), 'have')
            .replaceFirst(RegExp(r'^is\b'), 'are')
            .replaceFirst(RegExp(r'^was\b'), 'were')
      : reason;
  return '${_fieldName(specimen, field)} $verb';
}

/// Older APIs sometimes send prose in `message`, and sometimes copy a code or
/// serialized payload into it. Retain readable prose; keep internals behind
/// the diagnostic disclosure rather than exposing them on the review path.
String? _humanMessage(Object? raw) {
  final String? message = _nonempty(raw);
  if (message == null ||
      message.contains('_') ||
      message.contains('{') ||
      message.contains('}') ||
      RegExp(r'[a-zA-Z][a-zA-Z0-9]*:[a-zA-Z0-9_-]+').hasMatch(message) ||
      RegExp(
        r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',
        caseSensitive: false,
      ).hasMatch(message) ||
      RegExp(r'\b[0-9a-f]{32,}\b', caseSensitive: false).hasMatch(message)) {
    return null;
  }
  return message;
}

/// The summary the status strip carries, for a record that has blockers
/// (13 section 3.2).
///
/// A record with none carries no summary: a control that opens an empty list
/// is a control that does nothing (pass criterion 5.6), and the decision bar's
/// enabled approval already says that nothing is outstanding. The count starts
/// at one for that reason.
String blockersSummary(int count) =>
    count == 1 ? '1 thing blocks clearance' : '$count things block clearance';

/// What the sheet behind the summary is called.
const String blockersSheetTitle = 'What blocks clearance';

/// What the control that moves to one blocker is called.
const String goToBlockerLabel = 'Go to';

/// A count of readings as the first word of a sentence: "Two readings
/// differ", as 02 section 2.3 writes it.
String _countWord(int count) => switch (count) {
  2 => 'Two',
  3 => 'Three',
  4 => 'Four',
  5 => 'Five',
  _ => '$count',
};

String _regionName(Specimen specimen, Object? regionId) {
  final int index = specimen.regions.indexWhere(
    (Json r) => r['region_id'] == regionId,
  );
  return index < 0 ? 'this record' : 'Label ${index + 1}';
}
