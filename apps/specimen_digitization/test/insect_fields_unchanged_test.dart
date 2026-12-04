// An insect record reads exactly as it did before collection profiles could
// declare their own fields: the insect profile declares none, so each of its
// 20 fields keeps the name, the group and the order the client's own tables
// give it, and its reasons read in the same words. Every expectation here is
// written out, and holds with and without the declared-profile support.

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:specimen_digitization/src/models.dart';
import 'package:specimen_digitization/src/screens/workbench/blockers.dart';
import 'package:specimen_digitization/src/screens/workbench/field_presentation.dart';
import 'package:specimen_digitization/src/screens/workbench/fields_panel.dart';
import 'package:specimen_digitization/src/settlement_codes.dart';
import 'package:specimen_digitization/src/vocabulary.dart';
import 'package:specimen_ui/specimen_ui.dart';

import 'declared_profile_support.dart';
import 'widgets/harness.dart';

/// Each insect field's name, in its group, in the order its rows keep.
const Map<String, List<(String, String)>> insectFields =
    <String, List<(String, String)>>{
      'IDs': <(String, String)>[
        ('fmnh_ins_number', 'FMNH INS number'),
        ('collection_code', 'Collection code'),
      ],
      'Collection': <(String, String)>[
        ('country', 'Country'),
        ('province_state', 'Province or state'),
        ('county', 'County'),
        ('city', 'City'),
        ('precise_location', 'Precise location'),
        ('elevation_from_m', 'Elevation from (m)'),
        ('elevation_to_m', 'Elevation to (m)'),
        ('elevation_from_ft', 'Elevation from (ft)'),
        ('elevation_to_ft', 'Elevation to (ft)'),
        ('collectors', 'Collectors'),
        ('habitat', 'Habitat'),
        ('collection_method', 'Collection method'),
      ],
      'Date': <(String, String)>[
        ('date_visited_from', 'Date visited from'),
        ('date_visited_to', 'Date visited to'),
        ('date_identified', 'Date identified'),
        ('verbatim_dts', 'Verbatim D/T/S'),
      ],
      'Taxa': <(String, String)>[
        ('taxon', 'Taxon'),
        ('identified_by_irn', 'Identified by IRN'),
      ],
    };

/// The wire fixture's insect record with [open] as its optional fields'
/// doubts. `{label}` is the record's label region. The insect profile's
/// snapshot names its mandatory field and declares no fields of its own.
Json insectRecord({List<String> open = const <String>[]}) {
  final Json workspace = insectWorkspace();
  return <String, dynamic>{
    ...workspace,
    'open_reason_codes': <String>[
      for (final String code in open)
        code.replaceAll('{label}', labelRegionOf(workspace)),
    ],
    'run': <String, dynamic>{
      ...workspace['run'] as Json,
      'profile_snapshot': <String, dynamic>{
        'id': 'zoology_insects_slides',
        'mandatory_fields': <String>['fmnh_ins_number'],
      },
    },
  };
}

void main() {
  test('the insect profile declares no fields of its own', () {
    expect(
      publishedProfile('zoology_insects_slides').containsKey('fields'),
      isFalse,
    );
  });

  test('each insect field keeps its name, group and order', () async {
    final Specimen specimen = await specimenFrom(insectRecord());
    expect(specimen.fields, hasLength(20));
    for (final Json field in specimen.fields) {
      final String key = field['field_key'] as String;
      expect(field['display_name'], vocabularyLabel(key), reason: key);
      expect(field['required'], key == 'fmnh_ins_number', reason: key);
    }
    expect(<String, List<(String, String)>>{
      for (final String group in fieldReviewGroups)
        if (specimen.fields.any((Json f) => fieldReviewGroup(f) == group))
          group: <(String, String)>[
            for (final Json field
                in specimen.fields
                    .where((Json f) => fieldReviewGroup(f) == group)
                    .toList()
                  ..sort(
                    (Json a, Json b) =>
                        fieldReviewOrder(a).compareTo(fieldReviewOrder(b)),
                  ))
              (field['field_key'] as String, fieldReviewName(field)),
          ],
    }, insectFields);
  });

  test('an insect field carries its reasons in the same words', () async {
    final Json workspace = insectRecord(
      open: <String>[
        'marked:habitat:{label}:conflict',
        'mandatory_unresolved:collectors',
        'label_unsettled:country',
        'research_incomplete:county',
      ],
    );
    final Specimen specimen = await specimenFrom(workspace);
    expect(
      <String?, String>{
        for (final ClearanceBlocker issue in fieldAttentionFor(specimen))
          issue.fieldKey: issue.message,
      },
      <String, String>{
        'habitat': 'Habitat is marked for review on Label 1.',
        'collectors': 'Collectors need a supported value',
        'country': 'Country comes from a label that needs checking',
        'county': 'County was not checked before research stopped',
      },
    );
    expect(
      settlementPhrase(
        specimen,
        'marked:habitat:${labelRegionOf(workspace)}:conflict',
      ),
      'Habitat is marked for review on Label 1: another reading competes',
    );
    // A code naming a field the record does not hold reaches no field.
    expect(
      fieldAttentionFor(
        await specimenFrom(
          insectRecord(open: <String>['mandatory_unresolved:catalogue_number']),
        ),
      ),
      isEmpty,
    );
    expect(
      blockersFor(
        await specimenFrom(<String, dynamic>{
          ...insectRecord(),
          'reason_codes': <String>['identifier_format'],
        }),
      ).map((ClearanceBlocker b) => '${b.fieldKey}: ${b.message}'),
      <String>['fmnh_ins_number: Check the catalog number format'],
    );
  });

  testWidgets('the fields panel draws an insect record in its four groups', (
    WidgetTester tester,
  ) async {
    final Specimen specimen = (await tester.runAsync(
      () => specimenFrom(insectRecord()),
    ))!;
    await pumpComponent(
      tester,
      SingleChildScrollView(
        child: WorkbenchFields(
          specimen: specimen,
          anchors: const <String, GlobalKey>{},
          pending: const [],
          onPendingChanged: (_) {},
        ),
      ),
      size: const Size(900, 4000),
    );
    for (final MapEntry<String, List<(String, String)>> group
        in insectFields.entries) {
      final Finder section = find.byKey(
        ValueKey<String>('field-group:${group.key}'),
      );
      expect(section, findsOneWidget, reason: group.key);
      expect(
        tester
            .widgetList<UiDisclosure>(
              find.descendant(
                of: section,
                matching: find.byWidgetPredicate(
                  (Widget widget) =>
                      widget is UiDisclosure &&
                      widget.semanticsLabel != null &&
                      RegExp(
                        r', (required|optional)\. ',
                      ).hasMatch(widget.semanticsLabel!),
                ),
              ),
            )
            .map((UiDisclosure row) => row.title)
            .toSet(),
        <String>{for (final (String _, String name) in group.value) name},
        reason: group.key,
      );
    }
    expect(
      find.byKey(const ValueKey<String>('field-group:Other')),
      findsNothing,
    );
    expect(tester.takeException(), isNull);
  });
}
