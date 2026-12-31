#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXTENSION_DIR="${ROOT_DIR}/vscode-buildcrate"
VSIX_PATH="$(mktemp --suffix=.vsix)"

cleanup() {
    rm -f "${VSIX_PATH}"
}
trap cleanup EXIT

cd "${EXTENSION_DIR}"
npm install
npm run compile
npx --yes --package=node@22 --package=@vscode/vsce@4 \
    vsce package --out "${VSIX_PATH}"

if ! command -v code >/dev/null 2>&1; then
    echo "VS Code CLI 'code' is unavailable; cannot install the Buildcrate extension." >&2
    exit 1
fi

code --install-extension "${VSIX_PATH}" --force
