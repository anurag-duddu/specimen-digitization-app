// The fields panel on a cleared record of a collection whose profile declares
// its own fields: the rows sit in the profile's groups under the profile's
// names, and an optional field's open reason shows on its row. The record is
// shaped like one the pipeline cleared with a conflict mark on its
// description: number and name settled, the description's readings competing.

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:specimen_digitization/src/models.dart';
import 'package:specimen_digitization/src/screens/workbench/fields_panel.dart';
import 'package:specimen_ui/specimen_ui.dart';

import '../declared_profile_support.dart';
import '../ui_finders.dart';
import '../widgets/harness.dart';

void main() {
  Future<Specimen> cleared(WidgetTester tester) async => (await tester.runAsync(
    () => specimenFrom(
      declaredWorkspace(
        open: <String>[
          'unresolved_transcription:{label}',
          'mandatory_unresolved:county',
          'mandatory_unresolved:province_state',
          'marked:description:{label}:conflict',
          'label_unsettled:catalogue_number',
          'label_unsettled:name',
        ],
        runFindings: <Json>[
          // The settlement's own warning, as the run keeps it.
          <String, dynamic>{
            'rule_id': 'field_settlement',
            'severity': 'warning',
            'field_key': 'description',
            'reason_code': 'marked:description:{label}:conflict',
          },
        ],
      ),
    ),
  ))!;

  Future<void> showFields(WidgetTester tester, Specimen specimen) =>
      pumpComponent(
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

  Set<String> rowsOf(WidgetTester tester, String group) => tester
      .widgetList<UiDisclosure>(
        find.descendant(
          of: find.byKey(ValueKey<String>('field-group:$group')),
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
      .toSet();

  String count(WidgetTester tester, String group) => tester
      .widget<Text>(find.byKey(ValueKey<String>('field-group-count:$group')))
      .data!;

  Future<void> expectNeedsAttention(
    WidgetTester tester,
    String name,
    String reason,
  ) async {
    final UiDisclosure row = tester.widget<UiDisclosure>(uiDisclosure(name));
    expect(
      row.semanticsLabel!.endsWith('. Review needed'),
      isTrue,
      reason: row.semanticsLabel,
    );
    expect(row.collapsedIcon, isNull, reason: name);
    final Finder header = find
        .descendant(
          of: uiDisclosure(name),
          matching: find.byWidgetPredicate((Widget w) => w is Pressable),
        )
        .first;
    await tester.ensureVisible(header);
    await tester.tap(header);
    await tester.pumpAndSettle();
    expect(
      find.descendant(of: uiDisclosure(name), matching: find.text(reason)),
      findsOneWidget,
      reason: name,
    );
  }

  testWidgets('the rows sit in the profile\'s groups under the profile\'s '
      'names', (WidgetTester tester) async {
    await showFields(tester, await cleared(tester));
    expect(rowsOf(tester, 'IDs'), <String>{
      'Catalogue number',
      'Specimen number',
    });
    expect(rowsOf(tester, 'Taxa'), <String>{'Name', 'Meteorite class'});
    expect(rowsOf(tester, 'Collection'), <String>{
      'Country',
      'Province or state',
      'County',
      'City',
      'Precise location',
    });
    expect(rowsOf(tester, 'Date'), <String>{'Label date'});
    expect(rowsOf(tester, 'Other'), <String>{
      'Description',
      'Acquisition',
      'Specimen count',
      'Specimen weight',
    });
    expect(
      tester
          .widget<UiDisclosure>(uiDisclosure('Catalogue number'))
          .semanticsLabel,
      startsWith('Catalogue number, required. '),
    );
    expect(
      tester.widget<UiDisclosure>(uiDisclosure('Description')).semanticsLabel,
      startsWith('Description, optional. '),
    );
    expect(tester.takeException(), isNull);
  });

  testWidgets('an open reason shows on the declared field it names', (
    WidgetTester tester,
  ) async {
    await showFields(tester, await cleared(tester));
    // Number and name: settled values whose label is still in doubt.
    expect(count(tester, 'IDs'), '1 review · 1 missing');
    expect(count(tester, 'Taxa'), '1 review · 1 missing');
    // The description's conflict, and nothing else in its group.
    expect(count(tester, 'Other'), '1 review · 3 missing');
    await expectNeedsAttention(
      tester,
      'Catalogue number',
      'Catalogue number comes from a label that needs checking',
    );
    await expectNeedsAttention(
      tester,
      'Name',
      'Name comes from a label that needs checking',
    );
    await expectNeedsAttention(
      tester,
      'Description',
      'Description is marked for review on Label 1.',
    );
    // The run's own note still says why it is marked.
    expect(
      find.descendant(
        of: uiDisclosure('Description'),
        matching: find.text('Marked on Label 1: another reading competes.'),
      ),
      findsOneWidget,
    );
    await expectNeedsAttention(
      tester,
      'County',
      'County needs a supported value',
    );
    expect(tester.takeException(), isNull);
  });
}
