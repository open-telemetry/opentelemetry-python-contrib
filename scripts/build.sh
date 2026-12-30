#!/bin/sh

# This script builds wheels for the API, SDK, and extension packages in the
# dist/ dir, to be uploaded to PyPI.

set -ev

BASEDIR=$(dirname "$(readlink -f "$(dirname "$0")")")
DISTDIR=dist

(
  cd "$BASEDIR"

  # Ensure no untracked or modified files exist in the checkout before building
  status=$(git status --porcelain --untracked-files=normal)
  if [ -n "$status" ]; then
    echo "Error! Working tree is dirty before build:"
    printf '%s\n' "$status"
    exit 1
  fi

  mkdir -p "$DISTDIR"
  rm -rf "${DISTDIR:?}/"*

 # this is called by release workflow so don't list here independently released packages
 for d in exporter/*/ opentelemetry-instrumentation/ opentelemetry-contrib-instrumentations/ opentelemetry-distro/ instrumentation/*/ processor/*/ propagator/*/ resource/*/ sdk-extension/*/ util/*/ ; do
   (
     echo "building $d"
     cd "$d"
     # Some ext directories (such as docker tests) are not intended to be
     # packaged. Verify the intent by looking for a pyproject.toml.
     if [ -f pyproject.toml ]; then
       uv run --locked --only-group build --project "$BASEDIR" \
         uv build --no-build-isolation --out-dir "$BASEDIR/$DISTDIR/"
     fi
   )
 done
 rm -f "$BASEDIR/$DISTDIR/.gitignore"

 (
   cd "$DISTDIR"
   for x in * ; do
    # FIXME: Remove this once opentelemetry-resource-detector-azure package goes 1.X
    if echo "$x" | grep -Eq "^opentelemetry_(resource_detector_azure|util_genai).*(\.tar\.gz|\.whl)$"; then
      echo "Skipping $x because of manual upload by Azure maintainers."
      rm "$x"
    # opentelemetry-instrumentation-valkey-py is released independently via package-release.yml
    elif echo "$x" | grep -Eq "^opentelemetry_instrumentation_valkey_py-.*(\.tar\.gz|\.whl)$"; then
      echo "Skipping $x because it is released independently via package-release.yml."
      rm "$x"
    # NOTE: We filter beta vs 1.0 package at this point because we can read the
    # version directly from the .tar.gz/whl file
    elif echo "$x" | grep -Eq "^opentelemetry_.*-0\..*(\.tar\.gz|\.whl)$"; then
      :
    else
      echo "Skipping $x because it is not in pre-1.0 state and should be released using a tag."
      rm "$x"
    fi
   done
 )
)
