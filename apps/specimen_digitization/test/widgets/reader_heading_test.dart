import 'dart:io';
import 'dart:math' as math;

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:image/image.dart' as image;
import 'package:specimen_ui/specimen_ui.dart';
import 'package:specimen_digitization/src/screens/workbench/reader_heading.dart';
import 'package:specimen_digitization/src/screens/workbench/reader_identity.dart';

import 'harness.dart';

const nemotron = 'nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16';

double _luminance(double r, double g, double b) {
  double channel(double c) =>
      c <= 0.04045 ? c / 12.92 : math.pow((c + 0.055) / 1.055, 2.4).toDouble();
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

double _contrast(double a, double b) =>
    (math.max(a, b) + 0.05) / (math.min(a, b) + 0.05);

void main() {
  for (final model in [
    'Qwen/Qwen3-VL-30B-A3B-Instruct',
    'meta-models/Muse-Glimmer-30B',
    nemotron,
  ]) {
    testWidgets('$model remains readable at a narrow width and large text', (
      tester,
    ) async {
      tester.platformDispatcher.textScaleFactorTestValue = 2;
      addTearDown(tester.platformDispatcher.clearTextScaleFactorTestValue);
      final observation = <String, dynamic>{'model_id': model};
      await pumpComponent(
        tester,
        Align(
          alignment: Alignment.topLeft,
          child: SizedBox(
            width: 200,
            child: ReaderHeading(
              observation: observation,
              name: readerModelName(observation),
            ),
          ),
        ),
        size: const Size(390, 844),
      );
      await tester.pumpAndSettle();
      expect(find.text(model), findsOneWidget);
      final mark = tester.widget<Image>(find.byType(Image));
      expect(
        (mark.image as AssetImage).assetName,
        readerBrand(observation)!.asset,
      );
      expect(mark.excludeFromSemantics, isTrue);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('an unfamiliar model has accurate text and no invented mark', (
    tester,
  ) async {
    await pumpComponent(
      tester,
      const ReaderHeading(
        observation: {'model_id': 'unfamiliar/model-v7'},
        name: 'unfamiliar/model-v7',
      ),
    );
    expect(find.text('unfamiliar/model-v7'), findsOneWidget);
    expect(find.byType(Image), findsNothing);
  });

  for (final entry in productThemes.entries) {
    testWidgets(
      'the NVIDIA logo sits on the light mark plate in ${entry.key}',
      (tester) async {
        await pumpComponent(
          tester,
          const ReaderHeading(
            observation: {'model_id': nemotron},
            name: nemotron,
          ),
          theme: entry.value,
        );
        final plate = tester.widget<DecoratedBox>(
          find.ancestor(
            of: find.byType(Image),
            matching: find.byType(DecoratedBox),
          ),
        );
        final color = tester.element(find.byType(Image)).ui.color;
        expect((plate.decoration as BoxDecoration).color, color.markPlate);
        expect(color.markPlate, isNot(color.ground));
        if (entry.key == 'light') expect(color.markPlate, color.paper);
        final box = tester.getSize(find.byType(Image));
        expect(box.width, ReaderBrand.nvidia.width);
        expect(tester.takeException(), isNull);
      },
    );
  }

  test('the NVIDIA asset keeps its clear space and 10:1 contrast', () {
    final png = image.decodePng(
      File(ReaderBrand.nvidia.asset).readAsBytesSync(),
    )!;
    var left = png.width, top = png.height, right = -1, bottom = -1;
    var darkest = 1.0;
    for (final pixel in png) {
      if (pixel.a == 0) continue;
      left = math.min(left, pixel.x);
      right = math.max(right, pixel.x);
      top = math.min(top, pixel.y);
      bottom = math.max(bottom, pixel.y);
      if (pixel.a == 255) {
        darkest = math.min(
          darkest,
          _luminance(
            pixel.rNormalized.toDouble(),
            pixel.gNormalized.toDouble(),
            pixel.bNormalized.toDouble(),
          ),
        );
      }
    }
    // The wordmark's letters are 33 px tall at this resolution; NVIDIA asks
    // for at least that much clear space on every side.
    const letterHeight = 33;
    expect(left, greaterThanOrEqualTo(letterHeight));
    expect(top, greaterThanOrEqualTo(letterHeight));
    expect(png.width - 1 - right, greaterThanOrEqualTo(letterHeight));
    expect(png.height - 1 - bottom, greaterThanOrEqualTo(letterHeight));
    for (final ui in [UiColor.light, UiColor.dark]) {
      final plate = ui.markPlate;
      expect(
        _contrast(darkest, _luminance(plate.r, plate.g, plate.b)),
        greaterThanOrEqualTo(10),
      );
    }
  });
}
