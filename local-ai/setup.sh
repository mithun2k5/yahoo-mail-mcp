#!/bin/bash
# macOS: installs Ollama and a small local model, then checks the link to Yahoo Mail.
# Run ../setup.sh first: it stores your Yahoo app password in the Keychain. No sudo. Log: setup.log
cd "$(dirname "$0")" || exit 1
exec > >(tee setup.log) 2>&1
MODEL="${MAIL_MODEL:-gemma4:e2b-it-qat}"; APP=/Applications/Ollama.app; O="$APP/Contents/Resources/ollama"
PY=../venv/bin/python
fail(){ echo "STOP: $1"; exit 1; }
echo "== 1. This Mac"
[ "$(uname)" = Darwin ] || fail "this script is for macOS. See README.md for the manual steps"
echo "macOS $(sw_vers -productVersion), $(sysctl -n machdep.cpu.brand_string), $(( $(sysctl -n hw.memsize) / 1073741824 )) GB memory"
[ "$(sw_vers -productVersion | cut -d. -f1)" -ge 14 ] || fail "Ollama needs macOS 14 or newer"
[ -x "$PY" ] && [ -f ../config.json ] || fail "run the main installer first:  bash ../setup.sh"
"$PY" -m pip install --quiet -r requirements.txt || fail "could not install the Python packages"
echo "== 2. Ollama"
if [ ! -x "$O" ]; then
  T=$(mktemp -d); curl -fL --progress-bar -o "$T/Ollama.dmg" https://ollama.com/download/Ollama.dmg || fail "download failed"
  hdiutil attach -nobrowse -quiet -mountpoint "$T/mnt" "$T/Ollama.dmg" || fail "could not open the DMG"
  codesign --verify --deep --strict "$T/mnt/Ollama.app" && spctl -a -t exec "$T/mnt/Ollama.app" || { hdiutil detach -quiet "$T/mnt"; fail "signature check failed, not installing"; }
  echo "signature: OK"; cp -R "$T/mnt/Ollama.app" /Applications/ || { hdiutil detach -quiet "$T/mnt"; fail "copy failed"; }
  hdiutil detach -quiet "$T/mnt"
else echo "already installed"; fi
up(){ curl -fs http://127.0.0.1:11434/api/version >/dev/null; }
up || open -g "$APP" || fail "could not open $APP"
for i in $(seq 40); do up && break; sleep 1; done
up || fail "Ollama did not start"
echo "running"
echo "== 3. Model $MODEL"
"$O" pull "$MODEL" || fail "could not download the model"
echo "== 4. Yahoo Mail"
"$PY" -c 'import sys; sys.path.insert(0, ".."); import server; out = server.mail_status(); print("\n".join(l for l in out.splitlines() if l.startswith("IMAP:"))); sys.exit("FAILED" in out)' || fail "Yahoo did not accept the connection"
echo "== DONE"
echo "Start it with:  $(cd .. && pwd)/venv/bin/python $(pwd)/mail_ai.py"
