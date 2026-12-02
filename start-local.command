#!/bin/zsh
set -e
cd "${0:A:h}"

port=8765
while lsof -nP -t -iTCP:$port -sTCP:LISTEN >/dev/null; do
  (( port += 1 ))
  if (( port > 8799 )); then
    echo "Нет свободного порта для локального запуска"
    exit 1
  fi
done

echo "Запускаю Авто дизайн ревью: http://127.0.0.1:$port/"
export PORT=$port
PYTHONPYCACHEPREFIX=/tmp/autoreview-pycache .venv/bin/python server.py &
server_pid=$!
for attempt in {1..50}; do
  if lsof -nP -t -iTCP:$port -sTCP:LISTEN >/dev/null; then break; fi
  if ! kill -0 $server_pid 2>/dev/null; then
    wait $server_pid
    exit $?
  fi
  sleep 0.1
done
open "http://127.0.0.1:$port/"
wait $server_pid
