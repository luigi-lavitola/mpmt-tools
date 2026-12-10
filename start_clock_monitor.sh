#!/bin/bash
# start clock_monitor.py in background, unbuffered, log + csv in ~/git/logs
URL=${1:-http://localhost:8001/rpc}
mkdir -p ~/git/logs; cd ~/git/logs; ts=$(date +%Y%m%d_%H%M%S)
nohup ~/git/venv-mpmt/bin/python -u ~/git/mpmt-tools/clock_monitor.py --url "$URL" --period 1 --reset-counters \
      --csv clock_$ts.csv > clock_$ts.log 2>&1 &
echo "pid $! -> ~/git/logs/clock_$ts.log"
