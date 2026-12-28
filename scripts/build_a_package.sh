#!/bin/sh

# Copyright The OpenTelemetry Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# This script builds wheels for a single package when triggered from per-package release
# GitHub workflow (see .github/package-release.yml).
# The wheel is then published to PyPI by the workflow.

set -ev

if [ $PACKAGE_NAME ]; then
  pkg_name=${PACKAGE_NAME}
  pkg_version=${VERSION}
elif [ $GITHUB_REF ]; then
  pkg_name_and_version=${GITHUB_REF#refs/tags/*}
  pkg_name=${pkg_name_and_version%==*}
  pkg_version=${pkg_name_and_version#opentelemetry-*==}
else
  echo 'Failed to run script, missing workflow env variable GITHUB_REF or PACKAGE_NAME and VERSION.'
  exit 1
fi


basedir=$(git rev-parse --show-toplevel)

cd "$basedir"

# Ensure no untracked or modified files exist in the checkout before building
status=$(git status --porcelain --untracked-files=normal)
if [ -n "$status" ]; then
  echo "Error! Working tree is dirty before build:"
  printf '%s\n' "$status"
  exit 1
fi

# Validate version against PEP 440 conventions: https://packaging.pypa.io/en/latest/version.html
uv run --locked --only-group build --project "$basedir" \
  python3 -c "import sys; from packaging.version import Version; Version(sys.argv[1])" "$pkg_version"

distdir=${basedir}/dist
mkdir -p "$distdir"
rm -rf "${distdir:?}/"*

pyproject_toml_file_path=$(ls **/"$pkg_name"/pyproject.toml)

if [ -z "$pyproject_toml_file_path" ]; then
  echo "Error! pyproject.toml not found for $pkg_name, can't build."
  exit 1
fi

directory_with_package=$(dirname "$pyproject_toml_file_path")

cd "$directory_with_package"

uv run --locked --only-group build --project "$basedir" \
  uv build --no-build-isolation --sdist --out-dir "$distdir"
rm -f "$distdir/.gitignore"

cd "$distdir"

pkg_tar_gz_file=$(echo "$pkg_name" | sed 's/-/_/g')-${pkg_version}.tar.gz

echo "Checking if $pkg_tar_gz_file exists in dist/ directory."

# print the list of files in current directory
ls

if ! [ -f "$pkg_tar_gz_file" ]; then
  echo 'Error! Tag version does not match version built using latest package files.'
  exit 1
fi

# Build a wheel for the source distribution
uv run --locked --only-group build --project "$basedir" \
  uv build --no-build-isolation --wheel --out-dir "$distdir" "$pkg_tar_gz_file"
rm -f "$distdir/.gitignore"
