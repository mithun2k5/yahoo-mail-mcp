#!/bin/bash
# macOS: starts the local AI with NO internet access, then opens the email chat.
#   bash start.sh              chat about your Inbox
#   bash start.sh -f Travel    only the folder Travel
# macOS itself blocks the AI (Ollama) from every address except this computer.
cd "$(dirname "$0")" || exit 1
O=/Applications/Ollama.app/Contents/Resources/ollama; URL=http://127.0.0.1:11434
RULE='(version 1)(allow default)(deny network*)(allow network-bind (local ip "localhost:*"))(allow network-inbound (local ip "localhost:*"))(allow network-outbound (remote ip "localhost:*"))'
fail(){ echo "STOP: $1"; exit 1; }
[ -x "$O" ] || fail "Ollama is not installed. Run:  bash setup.sh"
# the block must really work, or we do not start
sandbox-exec -p "$RULE" /usr/bin/true || fail "macOS could not apply the network block"
for T in https://ollama.com https://1.1.1.1; do
  sandbox-exec -p "$RULE" /usr/bin/curl -s -m 5 -o /dev/null $T && fail "the network block does not work on this Mac"
done
# close a running Ollama: first the app, then its background server
up(){ curl -fs -m 2 $URL/api/version >/dev/null; }
if up; then
  echo "Closing the Ollama app ..."
  pkill -x -U "$(id -u)" Ollama; sleep 2
  for i in $(seq 10); do
    up || break
    for P in $(lsof -nP -tiTCP:11434 -sTCP:LISTEN); do
      case "$(ps -o comm= -p "$P")" in *[Oo]llama*) kill "$P";; esac
    done
    sleep 1
  done
fi
if up; then
  lsof -nP -iTCP:11434 -sTCP:LISTEN
  for P in $(lsof -nP -tiTCP:11434 -sTCP:LISTEN); do ps -o pid=,ppid=,user=,command= -p "$P"; done
  fail "something still uses port 11434 (see above). Close it, then try again"
fi
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11434 sandbox-exec -p "$RULE" "$O" serve > ollama.log 2>&1 & AI=$!
trap 'kill $AI 2>/dev/null; wait $AI 2>/dev/null' EXIT
for i in $(seq 60); do up && break; kill -0 $AI 2>/dev/null || break; sleep .5; done
up || fail "Ollama did not start. See ollama.log"
echo "Local AI started. macOS blocks its internet access."
if [ -n "$MAIL_RUN" ]; then "$MAIL_RUN" "$@"; else ../venv/bin/python mail_ai.py "$@"; fi
