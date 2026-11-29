#!/bin/bash
# Two-GPU benchmark on agent7 (219): IQ4_XS split over RTX 5060 Ti + RTX 3050, vs the single-GPU IQ3_XXS baseline.
# Runs detached; writes ~/bench2/DONE when finished. Restores qwen-server (IQ3, 5060 Ti only) at the end.
set -u
L=~/bench2/orchestrate.log
mkdir -p ~/bench2; : > $L
log() { echo "[$(date +%T)] $*" | tee -a $L; }
SRV=~/src/llama.cpp/build-multi/bin/llama-server
MODEL=~/models/candidates/Qwen3.6-35B-A3B-UD-IQ4_XS.gguf
CODING=merge_intervals,roman,lru_cache,parse_duration,topo_sort,edit_distance,dijkstra,spiral,json_get,token_bucket,fix_binary_search,word_ladder,calculator,regex_match

wait_up() { for i in $(seq 1 150); do curl -sf -m 3 localhost:8338/health >/dev/null && return 0; sleep 2; done; return 1; }

log "stopping qwen-server (IQ3, single GPU)"
systemctl --user stop qwen-server
sleep 3
log "starting IQ4_XS on both GPUs"
nohup $SRV --model $MODEL --alias qwen3.6-35b-a3b --host 127.0.0.1 --port 8338 --fit on --fit-target 768 -fa on -c 131072 \
  -ctk q8_0 -ctv q8_0 -np 1 -ub 256 -b 1024 --jinja --temp 0.6 --top-p 0.95 --top-k 20 > ~/bench2/server_iq4.log 2>&1 </dev/null &
SPID=$!
if ! wait_up; then
  log "IQ4 server failed to come up"; tail -30 ~/bench2/server_iq4.log >> $L
else
  log "IQ4 up. load time + memory:"
  grep -iE "n_ctx|offloaded|CUDA[01] model buffer|KV buffer|fit" ~/bench2/server_iq4.log | tail -12 >> $L
  nvidia-smi --query-gpu=index,name,memory.used,memory.total --format=csv,noheader >> $L
  log "run A: full suite (thinking on), IQ4 2-GPU"
  BENCH_OUT=~/bench2/iq4_2gpu python3 ~/bench_run.py > ~/bench2/iq4_2gpu.log 2>&1
  log "run B: coding thinking off, IQ4 2-GPU"
  BENCH_OUT=~/bench2/iq4_2gpu_nt BENCH_THINKING=0 python3 ~/bench_run.py --suites coding --n-coding 2 --only $CODING > ~/bench2/iq4_2gpu_nt.log 2>&1
  nvidia-smi --query-gpu=index,memory.used,temperature.gpu,power.draw --format=csv,noheader >> $L
fi
kill $SPID 2>/dev/null; sleep 5; kill -9 $SPID 2>/dev/null
log "restoring qwen-server (IQ3, 5060 Ti)"
systemctl --user start qwen-server
if wait_up; then
  log "run C: coding thinking off, IQ3 1-GPU (full 14 for a fair comparison)"
  BENCH_OUT=~/bench2/iq3_1gpu_nt BENCH_THINKING=0 python3 ~/bench_run.py --suites coding --n-coding 2 --only $CODING > ~/bench2/iq3_1gpu_nt.log 2>&1
else
  log "qwen-server did not come back!"
fi
log "PCIe RxErr so far this boot: $(sudo -n dmesg 2>/dev/null | grep -c RxErr)"
log done
echo 0 > ~/bench2/DONE
