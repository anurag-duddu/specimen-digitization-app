// A record of a collection whose profile declares its own fields: each field
// reads by the name its profile gives it, sits in the group its profile files
// it under, and carries the reasons the server names for it, as the 20 fields
// of the insect contract do. Before this, the app matched reasons only
// against those 20 keys, named the others by their lowercase key and put them
// all under "Other".

import 'package:flutter_test/flutter_test.dart';
import 'package:specimen_digitization/src/models.dart';
import 'package:specimen_digitization/src/screens/workbench/blockers.dart';
import 'package:specimen_digitization/src/screens/workbench/field_presentation.dart';
import 'package:specimen_digitization/src/settlement_codes.dart';

import 'declared_profile_support.dart';

const String generic = 'A specimen check needs review before approval';

Json fieldOf(Specimen specimen, String key) =>
    specimen.fields.singleWhere((Json field) => field['field_key'] == key);

void main() {
  test('a declared field reads by the name its profile gives it', () async {
    final Specimen specimen = await specimenFrom(declaredWorkspace());
    final Json profile = publishedProfile(economicGeologyProfile);
    expect(specimen.fields, hasLength((profile['fields'] as List).length));
    expect(
      <String, String>{
        for (final String key in <String>[
          'catalogue_number',
          'name',
          'description',
          'acquisition',
          'specimen_count',
          'label_date',
          'meteorite_class',
          'specimen_weight',
          'specimen_number',
        ])
          key: fieldReviewName(fieldOf(specimen, key)),
      },
      <String, String>{
        'catalogue_number': 'Catalogue number',
        'name': 'Name',
        'description': 'Description',
        'acquisition': 'Acquisition',
        'specimen_count': 'Specimen count',
        'label_date': 'Label date',
        'meteorite_class': 'Meteorite class',
        'specimen_weight': 'Specimen weight',
        'specimen_number': 'Specimen number',
      },
    );
    // Every name is the profile's own label, not one written here.
    for (final Json declared in (profile['fields'] as List).cast<Json>()) {
      if (contractFieldNames.containsKey(declared['key'])) continue;
      expect(
        fieldReviewName(fieldOf(specimen, declared['key'] as String)),
        declared['label'],
      );
    }
  });

  test('a field the insect contract also names keeps the name it has '
      'there', () async {
    final Specimen specimen = await specimenFrom(declaredWorkspace());
    expect(
      <String, String>{
        for (final String key in <String>[
          'country',
          'province_state',
          'county',
          'city',
          'precise_location',
        ])
          key: fieldReviewName(fieldOf(specimen, key)),
      },
      <String, String>{
        'country': 'Country',
        'province_state': 'Province or state',
        'county': 'County',
        'city': 'City',
        'precise_location': 'Precise location',
      },
    );
  });

  test('a declared field sits in the group its profile files it '
      'under', () async {
    final Specimen specimen = await specimenFrom(declaredWorkspace());
    expect(
      <String, List<String>>{
        for (final String group in fieldReviewGroups)
          group: <String>[
            for (final Json field
                in <Json>[...specimen.fields]..sort(
                  (a, b) => fieldReviewOrder(a).compareTo(fieldReviewOrder(b)),
                ))
              if (fieldReviewGroup(field) == group)
                field['field_key'] as String,
          ],
      },
      <String, List<String>>{
        'IDs': <String>['catalogue_number', 'specimen_number'],
        'Collection': <String>[
          'country',
          'province_state',
          'county',
          'city',
          'precise_location',
        ],
        'Date': <String>['label_date'],
        'Taxa': <String>['name', 'meteorite_class'],
        'Other': <String>[
          'description',
          'acquisition',
          'specimen_count',
          'specimen_weight',
        ],
      },
    );
  });

  test('an open reason reaches a declared field of a cleared record', () async {
    final Specimen specimen = await specimenFrom(
      declaredWorkspace(
        open: <String>[
          'unresolved_transcription:{label}',
          'label_unsettled:catalogue_number',
          'label_unsettled:name',
          'marked:description:{label}:conflict',
          'mandatory_unresolved:county',
          'mandatory_unresolved:acquisition',
        ],
      ),
    );
    expect(blockersFor(specimen), isEmpty);
    final List<ClearanceBlocker> attention = fieldAttentionFor(specimen);
    expect(
      <String?, String>{
        for (final ClearanceBlocker issue in attention)
          issue.fieldKey: issue.message,
      },
      <String, String>{
        'catalogue_number':
            'Catalogue number comes from a label that needs checking',
        'name': 'Name comes from a label that needs checking',
        'description': 'Description is marked for review on Label 1.',
        'county': 'County needs a supported value',
        'acquisition': 'Acquisition needs a supported value',
      },
    );
    // The conflict reads as a conflict.
    expect(
      attention
          .singleWhere(
            (ClearanceBlocker issue) => issue.fieldKey == 'description',
          )
          .detail,
      'Another reading competes with this value. Check it against the image.',
    );
    for (final String key in <String>[
      'catalogue_number',
      'name',
      'description',
    ]) {
      expect(
        fieldReviewStatus(fieldOf(specimen, key), hasIssues: true).needsReview,
        isTrue,
        reason: key,
      );
    }
  });

  test('a reason that holds a declared record names its field', () async {
    final Specimen specimen = await specimenFrom(
      declaredWorkspace(
        held: <String>[
          'mandatory_unresolved:name',
          'marked:catalogue_number:{label}:text_only',
          'identifier_format:catalogue_number',
        ],
      ),
    );
    final List<ClearanceBlocker> blockers = blockersFor(specimen);
    expect(
      <String>[
        for (final ClearanceBlocker blocker in blockers)
          '${blocker.fieldKey}: ${blocker.message}',
      ],
      <String>[
        'name: Name needs a supported value',
        'catalogue_number: Catalogue number is marked for review on Label 1.',
        'catalogue_number: Check the catalog number format',
      ],
    );
    expect(
      blockers.map((ClearanceBlocker blocker) => blocker.message),
      isNot(contains(generic)),
    );
  });

  test('the decision sheet names a declared field in a marked '
      'reason', () async {
    final Json workspace = declaredWorkspace();
    final Specimen specimen = await specimenFrom(workspace);
    expect(
      settlementPhrase(
        specimen,
        'marked:description:${labelRegionOf(workspace)}:conflict',
      ),
      'Description is marked for review on Label 1: another reading competes',
    );
  });
}
