#!/bin/sh
# Build both Python extensions from exactly the same engine sources. Leave the
# user's sibling checkout (including uncommitted work) untouched.
set -eu
cd "$(dirname "$0")/.."
engine=../poke-engine-doubles
rev=b100556f0227c46362cc483453fd4a985966f333
if ! git -C "$engine" cat-file -e "$rev^{commit}" 2>/dev/null; then
    echo "Missing poke-engine-doubles commit $rev. Run git -C $engine fetch origin feature/champions-damage-rolls before rebuilding." >&2
    exit 1
fi
out=.build/poke-engine-doubles
mkdir -p .build
stage=$(mktemp -d .build/engine.XXXXXX)
trap 'rm -rf "$stage"' EXIT
git -C "$engine" archive "$rev" Cargo.toml Cargo.lock LICENSE src tests poke-engine-py > "$stage/source.tar"
tar -xf "$stage/source.tar" -C "$stage"
mkdir -p "$out"
# Retain Cargo's target directory between builds.
for entry in Cargo.toml Cargo.lock LICENSE src tests poke-engine-py; do
    mv "$out/$entry" "$stage/old-$entry" 2>/dev/null || test ! -e "$out/$entry"
    mv "$stage/$entry" "$out/"
done
