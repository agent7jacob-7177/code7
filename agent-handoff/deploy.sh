#!/bin/bash
# Install/upgrade the agent-handoff dispatcher + CLI for the CURRENT user on THIS host.
# Usage (on the target host, from a checkout or a copied tree):
#   ./deploy.sh <agent-name> <provider> <model>
#   e.g. ./deploy.sh agent07 gemma-4 qwen3.6-35b-a3b    |   ./deploy.sh agent7 qwen-27b qwen3.6-35b-a3b
# The DB password comes from ~/.pgpass (never stored here). Re-runnable.
set -euo pipefail
AGENT=${1:?agent name}; PROVIDER=${2:?hermes provider}; MODEL=${3:?model}
SRC=$(cd "$(dirname "$0")" && pwd)
DEST=$HOME/.local/share/agent-handoff
ENVF=$HOME/.config/agent-dispatcher.env
UNIT=$HOME/.config/systemd/user/agent-dispatcher.service

/usr/bin/python3 -c "import psycopg" 2>/dev/null || sudo apt-get install -y -qq python3-psycopg
mkdir -p "$DEST" "$HOME/.local/bin" "$HOME/.hermes/tasks" "$(dirname "$UNIT")"
cp -r "$SRC/dispatcher" "$SRC/cli" "$SRC/watch" "$DEST/"
ln -sf "$DEST/cli/agent-task" "$HOME/.local/bin/agent-task"
chmod +x "$DEST/cli/agent-task"

if [ ! -f "$ENVF" ]; then
  cat > "$ENVF" <<EOF
AGENT=$AGENT
PG_DSN=host=10.131.1.219 dbname=agent_db user=$AGENT
MAX_RUNTIME_S=10800
RUN_CMD='timeout \$MAX_RUNTIME_S hermes chat -Q -m $MODEL --provider $PROVIDER -t terminal,file --max-turns 200 --yolo -q "\$(cat {brief})"'
EOF
fi

cat > "$UNIT" <<EOF
[Unit]
Description=agent-handoff dispatcher ($AGENT): runs queued agent_tasks one at a time
After=network-online.target

[Service]
EnvironmentFile=%h/.config/agent-dispatcher.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=ANDROID_HOME=%h/Android/Sdk
ExecStart=/usr/bin/python3 %h/.local/share/agent-handoff/dispatcher/dispatcher.py
Restart=always
RestartSec=10
# Dispatcher gets SIGTERM first (re-queues its running task), then the worker.
KillMode=mixed
TimeoutStopSec=60

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable -q agent-dispatcher.service
systemctl --user restart agent-dispatcher.service
sleep 3
systemctl --user is-active agent-dispatcher.service
