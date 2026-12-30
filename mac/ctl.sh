#!/bin/bash
# アプリ本体から呼ばれる: ctl.sh start | status | stop
DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-5057}"
URL="http://127.0.0.1:$PORT"
PIDFILE="$DIR/pid"
LOG="$DIR/log.txt"
export FACE_CHECKER_DIR="$DIR" PORT PYTHONUTF8=1 NO_BROWSER=1

ping() { [ "$(curl -s --noproxy '*' -m 2 "$URL/ping" 2>/dev/null)" = "face-checker" ]; }
alive() {
  [ -f "$PIDFILE" ] || return 1
  case "$(ps -ww -p "$(cat "$PIDFILE")" -o command= 2>/dev/null)" in *"$DIR/app/app.py"*) return 0;; esac
  return 1
}

launch() {
  nohup "$DIR/venv/bin/python" "$DIR/app/app.py" >"$LOG" 2>&1 </dev/null &
  echo $! >"$PIDFILE"
}
wait_ready() {
  n=0
  until ping; do
    n=$((n + 1))
    if ! alive || [ $n -gt 60 ]; then return 1; fi
    sleep 0.5
  done
}
port_free() { curl -s --noproxy '*' -m 2 -o /dev/null "$URL/ping"; [ $? -eq 7 ]; }

case "$1" in
start)
  if ! ping; then
    swapped=
    if ! alive; then
      # 準備済みの新しい版があれば切り替える。前の版は app.old に残す
      if [ -d "$DIR/app.new" ] && port_free; then
        rm -rf "$DIR/app.old"
        mv "$DIR/app" "$DIR/app.old" && mv "$DIR/app.new" "$DIR/app" && swapped=1
      fi
      [ -d "$DIR/app" ] || mv "$DIR/app.old" "$DIR/app"
      launch
    fi
    if ! wait_ready && [ -n "$swapped" ]; then
      # 新しい版が起動しなければ前の版に戻し、その版は二度と適用しない
      if alive; then kill -9 "$(cat "$PIDFILE")"; fi
      cp "$DIR/app/version.json" "$DIR/skip.json"
      rm -rf "$DIR/app"
      mv "$DIR/app.old" "$DIR/app"
      swapped=
      launch
      wait_ready
    fi
    if [ -n "$swapped" ] && [ -f "$DIR/app/mac/ctl.sh" ]; then
      cp "$DIR/app/mac/ctl.sh" "$DIR/ctl.tmp" && mv "$DIR/ctl.tmp" "$DIR/ctl.sh"
    fi
    if ! ping; then
      echo "顔写真チェッカーを起動できませんでした。" >&2
      tail -n 4 "$LOG" >&2
      exit 1
    fi
  fi
  open "$URL"
  ;;
status)
  if alive || ping; then echo running; else echo stopped; fi
  ;;
stop)
  curl -s --noproxy '*' -m 3 -X POST "$URL/quit" >/dev/null 2>&1
  n=0
  while alive && [ $n -lt 10 ]; do sleep 0.2; n=$((n + 1)); done
  if alive; then kill -9 "$(cat "$PIDFILE")"; fi
  rm -f "$PIDFILE"
  ;;
esac
exit 0
