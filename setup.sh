#!/usr/bin/env bash
# Gmail MCP one-command installer.
#
# Prerequisites: drop your OAuth `credentials.json` (Desktop-app type, downloaded
# from Google Cloud Console) into the same folder as this script, then run:
#
#     bash setup.sh
#
# The script will create a venv, install dependencies, run the OAuth consent
# flow, and wire the server into Claude Desktop's config.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

step() { printf "${GREEN}==>${NC} %s\n" "$1"; }
warn() { printf "${YELLOW}!! ${NC} %s\n" "$1"; }
fail() { printf "${RED}xx ${NC} %s\n" "$1" >&2; exit 1; }

# 1. credentials.json must be present
step "Checking for credentials.json"
if [[ ! -f "credentials.json" ]]; then
  fail "credentials.json is missing from $SCRIPT_DIR.
    Create an OAuth client (Application type: 'Desktop app') at
    https://console.cloud.google.com → APIs & Services → Credentials,
    download the JSON, and drop it in this folder as 'credentials.json'."
fi

# 2. python3 must be available
step "Checking Python"
if ! command -v python3 >/dev/null 2>&1; then
  fail "python3 not found. Install Python 3.10+ (e.g. brew install python)."
fi
PY_VERSION="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')"

# 3. Create venv
step "Creating virtualenv (.venv)"
if [[ ! -d ".venv" ]]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

# 4. Install dependencies
step "Installing dependencies"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

# 5. Trigger OAuth (writes token.json next to server.py)
step "Running OAuth consent flow (a browser window will open)"
warn "If you see Google's 'unverified app' warning, click Advanced → Go to <project>."
python server.py --auth-only

# 6. Wire into Claude Desktop config
step "Wiring server into Claude Desktop config"
CONFIG_PATH="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
mkdir -p "$(dirname "$CONFIG_PATH")"
if [[ ! -f "$CONFIG_PATH" ]]; then
  echo "{}" > "$CONFIG_PATH"
fi

# Backup once
BACKUP_PATH="$CONFIG_PATH.bak.$(date +%Y%m%d%H%M%S)"
cp "$CONFIG_PATH" "$BACKUP_PATH"

PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
SERVER_PATH="$SCRIPT_DIR/server.py"

python - "$CONFIG_PATH" "$PYTHON_BIN" "$SERVER_PATH" <<'PY'
import json, sys
config_path, python_bin, server_path = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(config_path) as f:
        cfg = json.load(f)
except (FileNotFoundError, json.JSONDecodeError):
    cfg = {}
cfg.setdefault("mcpServers", {})
cfg["mcpServers"]["gmail-send"] = {
    "command": python_bin,
    "args": [server_path],
}
with open(config_path, "w") as f:
    json.dump(cfg, f, indent=2)
print(f"   Updated {config_path}")
PY

step "Done."
echo
printf "Next: ${YELLOW}fully quit Claude Desktop with Cmd-Q${NC} and reopen it.\n"
printf "Then ask Claude: ${GREEN}\"What's my Gmail address?\"${NC} to verify.\n"
echo
echo "Backup of previous config: $BACKUP_PATH"
