/// What a collection profile declares about its own fields, as the run's
/// profile snapshot carries it: `run.profile_snapshot.fields`, each entry
/// with a `key`, a `label` and a `group`
/// (`application/collection_profiles.py`, `DeclaredField`: "`group` is where
/// the record screen shows it").
///
/// A profile that declares no fields (Insects) adds nothing here, so its
/// records keep the names, groups and order the client's own tables give
/// them.
library;

import 'models.dart';
import 'settlement_codes.dart';
import 'vocabulary.dart';

/// The group a profile files a field under: `ids`, `collection`, `date`,
/// `taxa` or `other`. Present only on a field its profile declares.
const String profileGroupKey = 'profile_group';

/// The field's place in its profile's declaration, counted from 0. Present
/// only on a field its profile declares.
const String profileOrderKey = 'profile_order';

/// The entries a workspace field takes from its profile: its name, and for a
/// declared field its group and its place in the declaration.
///
/// A field the specimen contract already names ([contractFieldNames]) keeps
/// the client's own name whatever the profile calls it, so one field reads
/// the same in every collection. A field only the profile declares is named
/// by the profile's `label`. A field neither names reads as its key in plain
/// words, as before.
Json profileFieldEntries(Object? profileSnapshot, String key) {
  final Object? declared = profileSnapshot is Map
      ? profileSnapshot['fields']
      : null;
  if (declared is List) {
    for (final (int index, Object? entry) in declared.indexed) {
      if (entry is! Map || entry['key'] != key) continue;
      final Object? label = entry['label'];
      final Object? group = entry['group'];
      return <String, dynamic>{
        'display_name':
            !contractFieldNames.containsKey(key) &&
                label is String &&
                label.trim().isNotEmpty
            ? label.trim()
            : vocabularyLabel(key),
        if (group is String) profileGroupKey: group,
        profileOrderKey: index,
      };
    }
  }
  return <String, dynamic>{'display_name': vocabularyLabel(key)};
}

/// The name a profile gives [key] on [specimen], when the record holds that
/// field and its profile declares it; else null.
String? profileFieldName(Specimen specimen, String key) {
  for (final Json field in specimen.fields) {
    if (field['field_key'] != key || field[profileOrderKey] is! int) continue;
    final Object? name = field['display_name'];
    return name is String && name.trim().isNotEmpty ? name : null;
  }
  return null;
}
