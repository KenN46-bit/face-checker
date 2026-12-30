#!/bin/bash
# このMac上に「顔写真チェッカー.app」を作る。更新するときも、もう一度実行するだけ。
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DIR="$HOME/Library/Application Support/FaceChecker"
APP="$HOME/Applications/顔写真チェッカー.app"

[ "$(uname)" = Darwin ] || { echo "このスクリプトはMac専用です。"; exit 1; }

ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; }
PY=""
for p in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)"; do
  [ -n "$p" ] && [ -x "$p" ] || continue
  # 開発者ツールがないと、標準の python3 はインストール画面を出すだけなので避ける
  if [ "$p" = /usr/bin/python3 ] && ! xcode-select -p >/dev/null 2>&1; then continue; fi
  if ok "$p"; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10以上が見つかりません。"
  echo "https://www.python.org/downloads/ からインストールして、もう一度実行してください。"
  exit 1
fi

echo "1/3 部品を準備しています…"
mkdir -p "$DIR" "$HOME/Applications"
if [ -f "$DIR/ctl.sh" ]; then /bin/bash "$DIR/ctl.sh" stop; fi
if ! ok "$DIR/venv/bin/python"; then "$PY" -m venv --clear "$DIR/venv"; fi
"$DIR/venv/bin/python" -m pip install -q --disable-pip-version-check -r "$SRC/requirements.txt"
rm -rf "$DIR/app.new" "$DIR/app.old" "$DIR/skip.json"
mkdir -p "$DIR/app/templates" "$DIR/app/models" "$DIR/app/mac"
cp "$SRC"/*.py "$SRC/requirements.txt" "$SRC/version.json" "$DIR/app/"
cp "$SRC/mac/ctl.sh" "$DIR/app/mac/"
cp "$SRC/templates/index.html" "$DIR/app/templates/"
cp "$SRC/mac/ctl.sh" "$DIR/ctl.sh"
cp "$SRC"/models/*.onnx "$DIR/app/models/" 2>/dev/null || true

echo "2/3 顔認識モデルを準備しています（初回は約40MBのダウンロード）…"
(cd "$DIR/app" && "$DIR/venv/bin/python" -c 'import faces; faces.ensure_models(); faces.FaceEngine()' 2>"$DIR/log.txt") ||
  { echo "モデルを準備できませんでした。"; tail -n 5 "$DIR/log.txt"; exit 1; }

echo "3/3 アプリを作っています…"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
osacompile -s -o "$TMP/a.app" "$SRC/mac/launcher.applescript"
cp -R "$TMP/a.app" "$TMP/plain.app"
# アイコンと名前を付けて署名し直す。失敗したら標準アイコンのまま使う
if "$DIR/venv/bin/python" - "$TMP/a.app/Contents/Info.plist" <<'P' &&
import plistlib, sys
p = plistlib.load(open(sys.argv[1], "rb"))
p.pop("CFBundleIconName", None)
p.update(CFBundleIconFile="applet", CFBundleIdentifier="local.face-checker", CFBundleName="顔写真チェッカー")
plistlib.dump(p, open(sys.argv[1], "wb"))
P
  rm -f "$TMP/a.app/Contents/Resources/Assets.car" &&
  cp "$SRC/mac/icon.icns" "$TMP/a.app/Contents/Resources/applet.icns" &&
  codesign --force --deep --sign - "$TMP/a.app" 2>/dev/null
then NEW="$TMP/a.app"; else NEW="$TMP/plain.app"; fi
rm -rf "$APP"
mv "$NEW" "$APP"

echo
echo "完成しました: $APP"
echo "次からは、このアプリのダブルクリックで起動できます。このウインドウは閉じて構いません。"
open -R "$APP"
open "$APP"
