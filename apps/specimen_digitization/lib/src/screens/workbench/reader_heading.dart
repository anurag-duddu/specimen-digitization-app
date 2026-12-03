import 'package:flutter/widgets.dart';
import 'package:specimen_ui/specimen_ui.dart';

import '../../models.dart';
import 'reader_identity.dart';

/// Recorded model text remains the heading; a verified mark supports it.
class ReaderHeading extends StatelessWidget {
  const ReaderHeading({
    super.key,
    required this.observation,
    required this.name,
  });

  final Json observation;
  final String name;

  @override
  Widget build(BuildContext context) {
    final brand = readerBrand(observation);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      mainAxisSize: MainAxisSize.min,
      children: [
        if (brand != null) ...[
          _ReaderMark(brand: brand),
          SizedBox(height: context.ui.space.s1),
        ],
        Text(name, style: context.ui.type.label),
      ],
    );
  }
}

/// A plated mark sits on a plain light surface in both modes; its clear space
/// is part of the asset, so the plate is exactly the image's box.
class _ReaderMark extends StatelessWidget {
  const _ReaderMark({required this.brand});

  final ReaderBrand brand;

  @override
  Widget build(BuildContext context) {
    final mark = Image.asset(
      brand.asset,
      width: brand.width,
      height: context.ui.space.s6,
      fit: BoxFit.contain,
      alignment: AlignmentDirectional.centerStart,
      excludeFromSemantics: true,
    );
    if (!brand.plated) return mark;
    return DecoratedBox(
      decoration: BoxDecoration(color: context.ui.color.markPlate),
      child: mark,
    );
  }
}
