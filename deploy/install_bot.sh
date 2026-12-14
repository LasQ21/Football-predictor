#!/bin/sh
# Install (or reinstall) the Telegram bot as a launchd user agent: starts at login, restarts on crash.
#   deploy/install_bot.sh
# Logs: logs/bot.err.log, logs/football_predictor.jsonl
# Stop/uninstall: launchctl bootout gui/$(id -u)/com.footballpredictor.bot && rm ~/Library/LaunchAgents/com.footballpredictor.bot.plist
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UV="$(command -v uv)" || { echo "uv not found: install it first (https://docs.astral.sh/uv/)"; exit 1; }
LABEL="com.footballpredictor.bot"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

grep -q '^TG_BOT=.' "$ROOT/.env" 2>/dev/null || { echo "TG_BOT is missing in $ROOT/.env"; exit 1; }
grep -q '^TG_CHAT_ID=.' "$ROOT/.env" || { echo "TG_CHAT_ID is missing: uv run scripts/telegram_chat_id.py"; exit 1; }

mkdir -p "$ROOT/logs" "$HOME/Library/LaunchAgents"
# launchd never rotates stdout/stderr files: keep one old copy of each once it passes 5 MB.
for f in "$ROOT/logs/bot.err.log" "$ROOT/logs/bot.out.log"; do
  if [ -f "$f" ] && [ "$(wc -c < "$f")" -gt 5242880 ]; then mv -f "$f" "$f.1"; fi
done
(cd "$ROOT" && "$UV" sync --quiet)
sed -e "s#__ROOT__#$ROOT#g" -e "s#__UV__#$UV#g" "$ROOT/deploy/$LABEL.plist" > "$DEST"
plutil -lint "$DEST"
if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  # bootout returns before the old job is gone; bootstrap right after it fails with error 5.
  i=0
  while launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 && [ $i -lt 20 ]; do
    sleep 0.5; i=$((i + 1))
  done
fi
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "installed: $DEST"
echo "logs: $ROOT/logs/bot.err.log"
