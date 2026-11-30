#!/bin/bash
# Screen one batch with GPT-6 Luna through Codex. Usage: luna_screen.sh s07
b=$1; cd "$(dirname "$0")/.." || exit 1
codex exec --ephemeral --skip-git-repo-check -m gpt-6-luna -c model_reasoning_effort=medium -s workspace-write -C "$PWD" \
  "Read SCREEN.md and follow it exactly. Screen every line of private/screen/$b.jsonl (about 470 lines; read the whole file in parts). Write the flagged lines as JSON Lines to private/labels/screen/$b.jsonl and nothing else in that file (an empty file if none). Judge each line by reading it; never use keyword rules. When done, print how many lines you read and how many you flagged." \
  < /dev/null > private/labels/screen/$b.log 2>&1
echo "$b exit $? flagged $(wc -l < private/labels/screen/$b.jsonl 2>/dev/null)"
