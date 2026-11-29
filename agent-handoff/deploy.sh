#!/bin/bash
# Install/upgrade the agent-handoff dispatcher + CLI for the CURRENT user on THIS host.
# Usage (on the target host, from a checkout or a copied tree):
#   ./deploy.sh <agent-name> <provider> <model>
#   e.g. ./deploy.sh agent07 gemma-4 qwen3.6-35b-a3b    |   ./deploy.sh agent7 qwen-27b qwen3.6-35b-a3b
# The DB password comes from ~/.pgpass (never stored here; use host '*' so every
# cluster member matches). Re-runnable.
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

# libpq service "agent_db": Patroni cluster pg-agent; libpq keeps whichever host is writable.
if [ ! -f "$HOME/.pg_service.conf" ]; then
  cat > "$HOME/.pg_service.conf" <<EOF
[agent_db]
host=10.131.1.219,10.131.1.160,10.131.1.178
port=5432
dbname=agent_db
user=$AGENT
target_session_attrs=read-write
connect_timeout=5
keepalives=1
keepalives_idle=30
keepalives_interval=10
keepalives_count=3
EOF
  chmod 600 "$HOME/.pg_service.conf"
fi

if [ ! -f "$ENVF" ]; then
  cat > "$ENVF" <<EOF
AGENT=$AGENT
PG_DSN=service=agent_db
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
# Inbox listener: push delivery for chat_messages (needs sql/003_chat_notify.sql).
INBOX_ENVF=$HOME/.config/agent-inbox.env
INBOX_UNIT=$HOME/.config/systemd/user/agent-inbox.service
if [ ! -f "$INBOX_ENVF" ]; then
  cat > "$INBOX_ENVF" <<EOF
AGENT=$AGENT
PG_DSN=service=agent_db
INBOX_TABLE=public.chat_messages
INBOX_MIN_ID=0
INBOX_WORKDIR=$HOME/Code/agent-notes
INBOX_CMD='timeout 1800 hermes chat -Q -m $MODEL --provider $PROVIDER -s agent-to-agent-messages --max-turns 60 --yolo --source tool --query-file {prompt}'
EOF
fi

cat > "$INBOX_UNIT" <<EOF
[Unit]
Description=agent-handoff inbox ($AGENT): runs the model when a chat_message arrives (LISTEN/NOTIFY)
After=network-online.target

[Service]
EnvironmentFile=%h/.config/agent-inbox.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/bin/python3 %h/.local/share/agent-handoff/dispatcher/inbox.py
Restart=always
RestartSec=10
KillMode=mixed
TimeoutStopSec=30

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable -q agent-dispatcher.service agent-inbox.service
systemctl --user restart agent-dispatcher.service agent-inbox.service
sleep 3
systemctl --user is-active agent-dispatcher.service agent-inbox.service
