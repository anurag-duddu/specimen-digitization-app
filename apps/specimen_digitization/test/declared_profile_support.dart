// A record of a collection whose profile declares its own fields (the nine
// geology and zoology collections), as the app receives it: the wire
// fixture's workspace response with the Economic Geology profile's fields,
// read through the real repository, so a test sees what the workbench sees.
//
// The profile is read from the published profiles themselves
// (src/specimen_digitization/application/profiles/published.json), so the
// names and groups a test expects are the ones the profile declares.

import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:specimen_digitization/src/api_repository.dart';
import 'package:specimen_digitization/src/models.dart';

const String economicGeologyProfile =
    'geology_economic_geology_meteorites_labels';

/// The published profile with [id].
Json publishedProfile(String id) {
  final Json published =
      jsonDecode(
            File(
              '../../src/specimen_digitization/application/profiles/'
              'published.json',
            ).readAsStringSync(),
          )
          as Json;
  return (published['profiles'] as List).cast<Json>().singleWhere(
    (Json profile) => profile['id'] == id,
  );
}

/// The wire fixture's workspace response: an insect record, 20 fields, whose
/// run names no profile fields.
Json insectWorkspace() =>
    (jsonDecode(
              File(
                'test/fixtures/backend-wire-examples.json',
              ).readAsStringSync(),
            )
            as Json)['workspace_response']
        as Json;

/// The one label region of the wire fixture's record.
String labelRegionOf(Json workspace) =>
    ((workspace['regions'] as List).single as Json)['region_id'] as String;

/// One field as the server sends it.
Json _value(String state, [String? literal]) => <String, dynamic>{
  'state': state,
  'value_state': state,
  'literal': literal,
  'parsed': literal,
  'normalized': null,
  'authority_id': null,
  'evidence_ids': <String>[],
};

/// An Economic Geology record shaped like one the pipeline cleared: number
/// and name settled, a description, and geography the label does not settle.
///
/// [held] are the reasons that hold it (`reason_codes`), [open] the optional
/// fields' doubts (`open_reason_codes`). `{label}` in a code is replaced by
/// the record's label region.
Json declaredWorkspace({
  List<String> held = const <String>[],
  List<String> open = const <String>[],
  List<Json> runFindings = const <Json>[],
}) {
  final Json workspace = insectWorkspace();
  final Json profile = publishedProfile(economicGeologyProfile);
  final String label = labelRegionOf(workspace);
  String named(String code) => code.replaceAll('{label}', label);
  const Map<String, (String, String?)> values = <String, (String, String?)>{
    'catalogue_number': ('supported', 'E 11031'),
    'name': ('supported', 'Hydrocarbons- Oil Shale'),
    'description': ('supported', 'Bituminous Shale,'),
    'province_state': ('ambiguous', null),
    'county': ('unresolved', null),
  };
  return <String, dynamic>{
    ...workspace,
    'disposition': held.isEmpty ? 'cleared' : 'needs_human_review',
    'reason_codes': <String>[for (final String code in held) named(code)],
    'open_reason_codes': <String>[for (final String code in open) named(code)],
    'validations': <Json>[],
    'fields': <String, dynamic>{
      for (final Json field in (profile['fields'] as List).cast<Json>())
        field['key'] as String: _value(
          values[field['key']]?.$1 ?? 'not_present',
          values[field['key']]?.$2,
        ),
    },
    'run': <String, dynamic>{
      ...workspace['run'] as Json,
      'profile_snapshot': <String, dynamic>{
        'id': profile['id'],
        'mandatory_fields': profile['mandatory_fields'],
        'fields': profile['fields'],
      },
      'findings': <Json>[
        for (final Json finding in runFindings)
          <String, dynamic>{
            ...finding,
            'reason_code': named(finding['reason_code'] as String),
          },
      ],
    },
  };
}

/// [workspace] as the repository hands it to the workbench.
Future<Specimen> specimenFrom(Json workspace) =>
    ApiSpecimenRepository(
      baseUrl: Uri.parse('http://localhost:8000'),
      token: () async => 'synthetic-test-token',
      appCheckToken: () async => 'synthetic-app-check',
      client: MockClient((http.Request request) async {
        if (request.url.path.endsWith('/content')) {
          return http.Response.bytes(<int>[1, 2, 3], 200);
        }
        return http.Response(jsonEncode(workspace), 200);
      }),
    ).specimen(
      const CollectionScope(
        organizationId: 'org',
        collectionId: 'collection',
        name: 'Synthetic collection',
      ),
      'sample',
    );
