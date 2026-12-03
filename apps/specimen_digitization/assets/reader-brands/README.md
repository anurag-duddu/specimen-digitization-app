# Reading model marks

Retrieved October 3, 2026. These assets identify the recorded model family,
independently of the service hosting inference. Unknown families receive no mark.
The complete recorded model identifier remains visible beside its reading.

## Qwen3-VL

- Official source: https://github.com/QwenLM/Qwen3-VL
- Original PNG linked in that project's README:
  https://qianwen-res.oss-accelerate.aliyuncs.com/Qwen3-VL/qwen3vllogo.png
- Local `qwen3-vl.png` preserves the original download bytes.
- SHA-256: `605e83f1c4e3bbeaf9402ce1e7e98ab2081bb72dc9a959f211ba19b73e6dd078`
- Used only for recorded Qwen3-VL family identifiers; this mark is not applied to
  older Qwen versions or unrelated hosting providers.

## Muse

- Official source: https://muse.ai/ , linked from Meta's announcement:
  https://about.fb.com/news/2026/09/introducing-muse-personal-ai-agent/
- That publisher explicitly says "Meta built Muse from the ground up" and
  directly links `http://muse.ai` in its rollout paragraph. The current site
  identifies its product as "Muse — Your Personal AI Agent" and its footer
  identifies Meta; this is not a mark sourced from the historical video service.
- Recorded model authority:
  https://research.meta.ai/blog/introducing-muse-glimmer-open-agentic-model
  links https://huggingface.co/meta-models/Muse-Glimmer-30B and says
  "We trained Muse Glimmer on Muse Spark's outputs". The publisher's Glimmer
  page at https://dev.meta.ai/models/muse-glimmer also links Muse Connectors
  on `muse.ai`.
- Original favicon: https://muse.ai/favicon.ico
- Local `muse-favicon.ico` preserves the original container bytes.
- Container SHA-256: `487d1ada58c7ab7958d447b6bd1653b5b1caf66ca974638a9dddfed573f407a2`
- `muse.png` is the unchanged 128 by 128 PNG payload embedded in that ICO.
  Extraction reads the ICO image-directory offset and length; it does not
  redraw, recolor, resize, or otherwise modify the PNG.
- PNG SHA-256: `3524e5dfc3b63a458edcee9c269428a69f5ff61f7140b62e1578a7907bc5b105`
- This is the publisher's Muse family/app mark, not a separate Glimmer-specific
  logo. Used only for recorded Muse-Glimmer identifiers. It does not identify
  DeepInfra or assert an unrecorded model version; other Muse-named models
  receive text alone until their matching mark is verified.

## NVIDIA (Nemotron 3.5 Super VL)

- Official source: NVIDIA's logo and brand usage page,
  https://www.nvidia.com/en-us/about-nvidia/legal-info/logo-brand-usage/ ,
  read and downloaded on December 1, 2026.
- Original SVG, the horizontal logo offered on that page:
  https://www.nvidia.com/content/nvidiaGDC/us/en_US/about-nvidia/legal-info/logo-brand-usage/_jcr_content/root/responsivegrid/nv_container_392921705/nv_container_412055486/nv_image.coreimg.svg/1776076920317/nvidia-logo-horz.svg
- SVG download: 2,783 bytes, SHA-256
  `4325ea0c4078941bce84b2b1c6f045c3daf36de44cfc4c89ac5c49186f4874e8`. It is a
  2560 by 1440 viewBox with two paths, `Eye_Mark` filled `#76b900` and
  `NVIDIA`, the wordmark, in the default black fill. The SVG is not bundled.
- How `nvidia.png` was made: the unmodified SVG was rendered by headless Google
  Chrome as an `<img>` 320 by 180 CSS pixels (0.125 px per SVG unit) on a
  transparent page, at device scale 1. The render was then cropped to the
  logo's opaque bounds plus 33 px of transparent canvas on every side. Nothing
  else was done: no recolouring, redrawing, resizing, effects or separation of
  the eye mark from the wordmark. 33 px is the height of the wordmark's letters
  in that render (257.9 SVG units), the clear space NVIDIA asks for.
- PNG: 325 by 116 pixels, 4,708 bytes, SHA-256
  `c49ea55cd9f6ecad770f04015c1598c7d5c03e30d8cfd3e7071782672ed7a498`. It is
  drawn 68 by 24 logical pixels, so it stays sharp up to about 4.8x.
- Rules from that page that bind how it is shown:
  - the eye mark and the wordmark are never separated or scaled independently,
    so the whole horizontal logo is used;
  - the logo is not recoloured, distorted, given effects or re-created;
  - clear space on all sides is at least the height of the "n" of the logo
    (kept inside the PNG);
  - the full two-colour logo is used where possible;
  - a minimum contrast ratio of 1:10 against the background;
  - no busy backgrounds;
  - the logo is shown as large as the space allows, never below NVIDIA's
    minimum size (the page states no figure).
- Background: the wordmark is black and may not be recoloured, so it cannot sit
  on the dark theme's ground. The heading always draws it on `markPlate`, a
  plain white surface token in `specimen_ui` that is white in both themes
  (21:1 against the black wordmark). The clear space is inside the plate.
- Authority: the page lists "educational or research applications that use
  NVIDIA technologies and products" among its examples of approved logo usage;
  this application reads specimen labels with NVIDIA's Nemotron model. The
  project owner's typed request on December 1, 2026: "lol I meant look at their
  brand guidelines you will find the exact logo".
- Used only for recorded NVIDIA-Nemotron-3.5-Super-VL identifiers (for
  example `...-120B-A12B-BF16` and `...-120B-A12B-NVFP4`); other NVIDIA models,
  including other Nemotron models, receive text alone.

These are the original publishers' marks; attribution and source custody are
retained here. Flutter bundles only the three PNG assets declared in
pubspec.yaml.
