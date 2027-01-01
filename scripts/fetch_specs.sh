#!/bin/sh
# Download the published API files that tests/test_specs.py checks against.
# They are not copied into this repository, because each has its own licence.
set -eu
cd "$(dirname "$0")/.."
mkdir -p specs

fetch() { # folder, repository, commit
  if [ ! -d "specs/$1/.git" ]; then git init -q "specs/$1"; fi
  git -C "specs/$1" fetch -q --depth 1 "https://github.com/$2.git" "$3"
  git -C "specs/$1" checkout -q FETCH_HEAD
  echo "specs/$1 is $2 at $3"
}

fetch g2p-connect G2P-Connect/specs a8d7985fef017caa86493aa1747d8d5ec92cadf5
fetch spdci SPDCI/standards a406e097010e6bf2a0de203acf8324a0d6f3ac4a
fetch mojaloop mojaloop/mojaloop-specification c65d78961d204e19a7afa3aa84d646ac8ba54e93
fetch esignet mosip/esignet db528423dac7898ad546cb7b2f5f867a949676a7
