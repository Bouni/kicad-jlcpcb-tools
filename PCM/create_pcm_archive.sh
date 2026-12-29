#!/bin/sh

# heavily inspired by https://github.com/4ms/4ms-kicad-lib/blob/master/PCM/make_archive.sh
set -eu

if [ $# -lt 1 ] || [ $# -gt 3 ]; then
	echo "Usage: $0 <tag> [<pcm-version> [<status>]]"
	echo "The PCM version defaults to the tag, and the status to stable."
	exit 1
fi

# The release tag names the zip and its download URL. KiCad's plugin manager
# sees the PCM version and status instead: a nightly tagged nightly-2026-12-16
# is version 2026.1216, status development (see scripts/release_versions.py).
TAG=$1
VERSION=${2:-$TAG}
STATUS=${3:-stable}
ARCHIVE_DIR="PCM/archive"
PLUGINS_DIR="$ARCHIVE_DIR/plugins"
RESOURCES_DIR="$ARCHIVE_DIR/resources"
ZIP_FILE="PCM/KiCAD-PCM-$TAG.zip"
METADATA_FILE="$ARCHIVE_DIR/metadata.json"

sed_inplace() {
	sed -i.bak "$1" "$2"
	rm -f "$2.bak"
}

export_zip_data() {
	echo "Gather data for repo rebuild"
	DOWNLOAD_SHA256=$(shasum --algorithm 256 "$ZIP_FILE" | awk '{print $1}')
	DOWNLOAD_SIZE=$(wc -c < "$ZIP_FILE" | tr -d '[:space:]')
	DOWNLOAD_URL="https:\/\/github.com\/Bouni\/kicad-jlcpcb-tools\/releases\/download\/$TAG\/KiCAD-PCM-$TAG.zip"
	INSTALL_SIZE=$(unzip -l "$ZIP_FILE" | awk 'END{print $1}')

	if [ -n "${GITHUB_ENV:-}" ]; then
		echo "VERSION=$VERSION" >> "$GITHUB_ENV"
		echo "STATUS=$STATUS" >> "$GITHUB_ENV"
		echo "DOWNLOAD_SHA256=$DOWNLOAD_SHA256" >> "$GITHUB_ENV"
		echo "DOWNLOAD_SIZE=$DOWNLOAD_SIZE" >> "$GITHUB_ENV"
		echo "DOWNLOAD_URL=$DOWNLOAD_URL" >> "$GITHUB_ENV"
		echo "INSTALL_SIZE=$INSTALL_SIZE" >> "$GITHUB_ENV"
	else
		echo "VERSION=$VERSION"
		echo "STATUS=$STATUS"
		echo "DOWNLOAD_SHA256=$DOWNLOAD_SHA256"
		echo "DOWNLOAD_SIZE=$DOWNLOAD_SIZE"
		echo "DOWNLOAD_URL=$DOWNLOAD_URL"
		echo "INSTALL_SIZE=$INSTALL_SIZE"
	fi
}

# With REUSE_ZIP=true, $ZIP_FILE is the zip already on the release: report
# its checksum and sizes rather than build a new one. A new build differs from
# it, since zip records when each file was checked out, and the plugin manager
# may list the published zip's checksum already.
if [ "${REUSE_ZIP:-false}" = true ]; then
	echo "Reuse $ZIP_FILE"
	rm -rf "$ARCHIVE_DIR"
	mkdir -p "$ARCHIVE_DIR"
	unzip -p "$ZIP_FILE" metadata.json > "$METADATA_FILE"
	for field in "\"version\": \"$VERSION\"" "\"status\": \"$STATUS\""; do
		if ! grep -q "$field" "$METADATA_FILE"; then
			echo "$ZIP_FILE does not have $field"
			exit 1
		fi
	done
	export_zip_data
	exit 0
fi

echo "Clean up old files"
rm -f PCM/*.zip
rm -rf "$ARCHIVE_DIR"

echo "Create folder structure for ZIP"
mkdir -p "$PLUGINS_DIR" "$RESOURCES_DIR"

echo "Copy top-level files"
for file in VERSION LICENSE default_settings.json ./*.py ./*.png; do
	[ -e "$file" ] || continue
	cp "$file" "$PLUGINS_DIR"
done

echo "Copy directories"
for dir in icons lib common dblib core bom_estimation enrichment variant kicad_backend impedance grid_helpers app jlcfootprint; do
	cp -R "$dir" "$PLUGINS_DIR"
done

echo "Copy supported helper scripts"
mkdir -p "$PLUGINS_DIR/scripts"
cp scripts/example_post_generate_git_checkpoint.sh "$PLUGINS_DIR/scripts"

echo "Prune tests and caches from packaged plugin"
find "$PLUGINS_DIR" -type d \( -name 'tests' -o -name 'test' -o -name '__pycache__' -o -name '.pytest_cache' -o -name '.ruff_cache' -o -name '.mypy_cache' \) -prune -exec rm -rf {} +
find "$PLUGINS_DIR" -type f \( -name 'test_*.py' -o -name '*_test.py' -o -name 'conftest.py' -o -name 'pytest.ini' -o -name '*.pyc' -o -name '*.pyo' -o -name '.DS_Store' -o -name 'ruff.toml' \) -delete

cp PCM/icon.png "$RESOURCES_DIR"
cp PCM/metadata.template.json "$METADATA_FILE"

echo "Write version info to file"
echo "$TAG" > "$PLUGINS_DIR/VERSION"

echo "Modify archive metadata.json"
sed_inplace "s/VERSION_HERE/$VERSION/g" "$METADATA_FILE"
sed_inplace "s/STATUS_HERE/$STATUS/g" "$METADATA_FILE"
sed_inplace '/"kicad_version":/s/,$//' "$METADATA_FILE"
for placeholder in SHA256_HERE DOWNLOAD_SIZE_HERE DOWNLOAD_URL_HERE INSTALL_SIZE_HERE; do
	sed_inplace "/$placeholder/d" "$METADATA_FILE"
done

echo "Zip PCM archive"
(cd "$ARCHIVE_DIR" && zip -r "../KiCAD-PCM-$TAG.zip" .)

export_zip_data
