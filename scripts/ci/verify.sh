#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
flutter_root="$repo_root/apps/specimen_digitization"
design_system_root="$flutter_root/packages/specimen_ui"
widgetbook_root="$repo_root/apps/specimen_widgetbook"
firebase_options="$flutter_root/lib/firebase_options.dart"
ci_firebase_options="$flutter_root/lib/firebase_options.ci.dart"
created_ci_options=0

require_version() {
  local tool="$1"
  local actual="$2"
  local expected="$3"

  if [[ "$actual" != "$expected" ]]; then
    printf '%s %s is required; found %s.\n' "$tool" "$expected" "$actual" >&2
    exit 1
  fi
}

restore_local_state() {
  if [[ "$created_ci_options" -eq 1 && -f "$firebase_options" ]]; then
    rm -f "$firebase_options"
  fi
}
trap restore_local_state EXIT HUP INT TERM

cd "$repo_root"

command -v uv >/dev/null 2>&1 || {
  printf 'uv is required. Install the pinned project version documented in docs/DEPLOYMENT.md.\n' >&2
  exit 1
}
command -v flutter >/dev/null 2>&1 || {
  printf 'Flutter is required. Install the pinned project version documented in docs/DEPLOYMENT.md.\n' >&2
  exit 1
}
command -v firebase >/dev/null 2>&1 || {
  printf 'Firebase CLI is required. Install version 15.8.0.\n' >&2
  exit 1
}

require_version "uv" "$(uv --version | awk '{print $2}')" "0.12.5"
require_version "Flutter" "$(flutter --version | awk 'NR == 1 {print $2}')" "3.38.5"
require_version "Firebase CLI" "$(firebase --version)" "15.8.0"

if [[ ! -f "$firebase_options" ]]; then
  cp "$ci_firebase_options" "$firebase_options"
  created_ci_options=1
  printf 'Using the credential-free FlutterFire placeholder for local verification.\n'
fi

uvx --from pre-commit==4.5.1 pre-commit run --all-files
uv sync --frozen --extra heic
uv run python scripts/ci/python_shards.py local --count "${PYTHON_TEST_SHARDS:-6}"
uv run python scripts/ci/check_ui_strings.py \
  --baseline scripts/ci/ui_strings_baseline.txt

# The design system package is analyzed and tested on its own, because its
# gates are the ones that fail first: a token that loses contrast or a
# primitive that breaks the control contract should not need a screen test to
# surface it.
cd "$flutter_root"
flutter pub get --enforce-lockfile

cd "$design_system_root"
flutter pub get
flutter analyze --fatal-infos
flutter test

# The standalone catalog documents the same package, but has its own locked
# dependencies, interactions and web entry point to validate.
cd "$widgetbook_root"
flutter pub get --enforce-lockfile
dart format --output=none --set-exit-if-changed lib test
flutter analyze --fatal-infos
flutter test
flutter build web --release

cd "$flutter_root"
flutter analyze --fatal-infos
flutter test

# Compile the real OAuth listener and exercise cross-origin popup messages in
# an isolated Chrome profile. VM widget tests cannot cover WindowProxy interop.
node "$repo_root/scripts/ci/check_intake_auth_session_browser.cjs"

# Formatting is a gate rather than a habit. The wave G integration formatted
# the whole tree once; from there on a file that drifts fails here instead of
# turning a later review into a diff of whitespace. It covers the client and
# the design system and nothing else: the frozen Dart under
# docs/execution/qa-evidence is evidence, and evidence is not reformatted.
dart format --output=none --set-exit-if-changed \
  lib test packages/specimen_ui/lib packages/specimen_ui/test

flutter build web --release

# The artifact, before anything can deploy it. Every route the router declares
# has to answer with the application shell under the rewrites firebase.json
# declares and carry the security headers it declares, the design system
# gallery has to be absent from the release bundle, and deployment.json, where
# a build has one, has to be the marker the deploy guard accepts. Loopback
# only; it contacts no host and deploys nothing.
cd "$repo_root"
uv run python scripts/ci/smoke_web_routes.py

printf 'All local CI gates passed. This script does not deploy.\n'
