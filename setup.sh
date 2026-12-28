#!/bin/bash
# Yahoo Mail MCP - one-shot installer for macOS.
# Run:  bash ~/.yahoo-mail-mcp/setup.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
SERVICE="yahoo-mail-mcp"

echo "==> Yahoo Mail MCP setup"
cd "$DIR"

# -------------------------------------------------------------------------
# 0. Find a Python >= 3.10  (Apple's /usr/bin/python3 is 3.9 and too old)
# -------------------------------------------------------------------------
find_python() {
  local p
  for p in \
      "$(command -v python3.14 2>/dev/null || true)" \
      "$(command -v python3.13 2>/dev/null || true)" \
      "$(command -v python3.12 2>/dev/null || true)" \
      "$(command -v python3.11 2>/dev/null || true)" \
      "$(command -v python3.10 2>/dev/null || true)" \
      /opt/homebrew/bin/python3 \
      /usr/local/bin/python3 \
      "$HOME/anaconda3/bin/python3" \
      "$HOME/opt/anaconda3/bin/python3" \
      /opt/anaconda3/bin/python3 \
      "$HOME/miniconda3/bin/python3" \
      "$HOME/.pyenv/shims/python3" \
      "$(command -v python3 2>/dev/null || true)" \
      /usr/bin/python3
  do
    [ -n "$p" ] && [ -x "$p" ] || continue
    if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      echo "$p"; return 0
    fi
  done
  return 1
}

if ! PY="$(find_python)"; then
  cat <<'NOPY'
    No Python 3.10+ found. The MCP SDK requires it; macOS ships 3.9.
    Install one, then re-run this script:

      brew install python@3.12          # Homebrew
      conda create -y -n mcp python=3.12 && conda activate mcp   # conda

NOPY
  exit 1
fi
echo "    using $PY ($("$PY" -c 'import sys;print(".".join(map(str,sys.version_info[:3])))'))"

# -------------------------------------------------------------------------
# 1. Yahoo address + app password (reuse if already set up)
# -------------------------------------------------------------------------
REUSE=no
if [ -f config.json ]; then
  EXISTING="$("$PY" -c "import json;print(json.load(open('config.json')).get('email',''))" 2>/dev/null || true)"
  if [ -n "$EXISTING" ] && security find-generic-password -s "$SERVICE" -a "$EXISTING" -w >/dev/null 2>&1; then
    read -r -p "Credentials for $EXISTING already stored. Reuse them? [Y/n] " ANS
    case "${ANS:-Y}" in [Nn]*) REUSE=no ;; *) REUSE=yes; YMAIL="$EXISTING" ;; esac
  fi
fi

if [ "$REUSE" = no ]; then
  read -r -p "Your Yahoo address: " YMAIL
  [ -n "$YMAIL" ] || { echo "No address given."; exit 1; }
  "$PY" -c "import json,sys; json.dump({'email': sys.argv[1]}, open('config.json','w'), indent=2)" "$YMAIL"
  chmod 600 config.json
  echo "    wrote $DIR/config.json"

  cat <<'NOTE'

    You need a Yahoo APP PASSWORD (not your login password):
      https://login.yahoo.com/account/security
      -> "External connections" -> "Create app password"
    Use a browser you've been signed into Yahoo with for a few days,
    not an Incognito window, or the option won't appear.
    Spaces in the password are stripped automatically.

NOTE
  read -r -s -p "Paste the app password (hidden): " YPASS; echo
  [ -n "$YPASS" ] || { echo "No password given."; exit 1; }
  security add-generic-password -s "$SERVICE" -a "$YMAIL" -w "$YPASS" -U
  unset YPASS
  echo "    stored in login Keychain under service '$SERVICE'"
else
  echo "    reusing stored credentials for $YMAIL"
fi

# -------------------------------------------------------------------------
# 2. Isolated Python env
# -------------------------------------------------------------------------
echo "==> Creating venv and installing the MCP SDK"
rm -rf venv
"$PY" -m venv venv
./venv/bin/python -m pip install --quiet --upgrade pip
./venv/bin/python -m pip install --quiet mcp
echo "    $DIR/venv ready ($(./venv/bin/python -c 'import mcp,sys;print("mcp",mcp.__version__ if hasattr(mcp,"__version__") else "ok")' 2>/dev/null || echo 'mcp installed'))"

# -------------------------------------------------------------------------
# 3. Start fresh: drop the old half-built index
# -------------------------------------------------------------------------
rm -f yahoo_mail.db yahoo_mail.db-wal yahoo_mail.db-shm 2>/dev/null || true

# -------------------------------------------------------------------------
# 4. Smoke test against Yahoo
# -------------------------------------------------------------------------
echo "==> Testing the Yahoo connection"
./venv/bin/python - <<'PY'
import sys; sys.path.insert(0, ".")
import server
out = server.mail_status()
# folder names can be private (banks, employers), so show only the result line
print("\n".join("    " + l for l in out.splitlines() if l.startswith("IMAP:")))
if "FAILED" in out:
    print("\n    Auth failing? Confirm you pasted an APP password, not your")
    print("    login password, and that it has not been revoked.")
    sys.exit(1)
PY

# -------------------------------------------------------------------------
# 5. Register with Claude Desktop (merge, never overwrite)
# -------------------------------------------------------------------------
echo "==> Registering with Claude Desktop"
mkdir -p "$(dirname "$CFG")"
CFG="$CFG" DIR="$DIR" "$PY" <<'PY'
import json, os, shutil
cfg, d = os.environ["CFG"], os.environ["DIR"]
data = {}
if os.path.exists(cfg):
    shutil.copy(cfg, cfg + ".bak")
    try:
        data = json.load(open(cfg))
    except Exception:
        data = {}
servers = data.setdefault("mcpServers", {})
servers["yahoo-mail"] = {
    "command": os.path.join(d, "venv", "bin", "python"),
    "args": [os.path.join(d, "server.py")],
}
json.dump(data, open(cfg, "w"), indent=2)
others = [k for k in servers if k != "yahoo-mail"]
print("    registered 'yahoo-mail' alongside:", ", ".join(others) or "(no other servers)")
print("    backup at", cfg + ".bak")
PY

cat <<'DONE'

==> Done. Quit Claude Desktop completely (Cmd-Q) and reopen it.

    Then try:
      "Sync my Yahoo inbox"
      "Show me unread mail from this week"
      "Find every LinkedIn email older than a year"
      "Delete those"          <- previews first, asks you to confirm

DONE
