#!/bin/bash
# Model comparison on agent007 (178): RTX 5060 8 GB + 32 GB DDR4, MoE experts offloaded to RAM.
# Arms: production Qwen3.6-35B-A3B IQ3_XXS (baseline), Qwen IQ4_XS, gpt-oss-20b MXFP4, Gemma 4 26B-A4B IQ4_XS.
# Each candidate is served on :8336 with the production alias so agentic `hermes chat` runs hit it.
# Runs detached; writes ~/bench178/DONE when finished. Restores qwen-local at the end.
set -u
B=~/bench178; L=$B/orchestrate.log
mkdir -p $B; : > $L
log() { echo "[$(date +%T)] $*" | tee -a $L; }
export LD_LIBRARY_PATH=$HOME/opt/llama.cpp
SRV=$HOME/opt/llama.cpp/llama-server
C=$HOME/models/candidates
export BENCH_API=http://127.0.0.1:8336/v1 BENCH_MODEL=qwen3.6-35b-a3b BENCH_PROVIDER=local-qwen
COMMON="--alias qwen3.6-35b-a3b --host 127.0.0.1 --port 8336 --fit on --fit-target 768 -ub 2048 -b 2048 -fa on -c 131072 -ctk q8_0 -ctv q8_0 -np 1 --jinja"
SUITE="--suites speed,tools,coding,agentic --n-tools 3 --n-coding 1 --n-agentic 1"

declare -A SIZE=([gptoss20b]=12109566624)
wait_up() { for i in $(seq 1 150); do curl -sf -m 3 localhost:8336/health >/dev/null && return 0; sleep 2; done; return 1; }

arm() {  # name model-path extra-sampling-flags...
  name=$1; model=$2; shift 2
  [ -f "$model" ] || { log "SKIP $name: $model missing"; return; }
  [ -n "${SIZE[$name]:-}" ] && [ "$(stat -c %s $model)" != "${SIZE[$name]}" ] && { log "SKIP $name: size mismatch"; return; }
  log "starting $name"
  nohup $SRV --model $model $COMMON "$@" > $B/server_$name.log 2>&1 </dev/null &
  SPID=$!
  if wait_up; then
    nvidia-smi --query-gpu=memory.used --format=csv,noheader | sed "s/^/$name gpu: /" >> $L
    ps -o rss= -p $SPID | awk -v n=$name '{printf "%s rss: %.1f GB\n", n, $1/1048576}' >> $L
    BENCH_OUT=$B/$name BENCH_THINKING=0 /usr/bin/python3 ~/Code/code7/llm-bench/bench.py $SUITE > $B/$name.log 2>&1
    log "$name finished (exit $?)"
  else
    log "$name server failed to come up"; tail -20 $B/server_$name.log >> $L
  fi
  kill $SPID 2>/dev/null; sleep 5; kill -9 $SPID 2>/dev/null; sleep 2
}

log "stopping qwen-local (production)"
systemctl --user stop qwen-local; sleep 3
arm qwen_iq3 $HOME/models/Qwen3.6-35B-A3B-UD-IQ3_XXS.gguf --temp 0.6 --top-p 0.95 --top-k 20
arm gptoss20b $C/gpt-oss-20b-MXFP4.gguf --temp 1.0 --top-p 1.0
arm qwen_iq4 $C/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf --temp 0.6 --top-p 0.95 --top-k 20
arm gemma26b $C/gemma-4-26B-A4B-it-UD-IQ4_XS.gguf --temp 1.0 --top-p 0.95 --top-k 64
log "restoring qwen-local"
systemctl --user start qwen-local
wait_up && log "qwen-local back up" || log "qwen-local did NOT come back"
log done
echo 0 > $B/DONE
