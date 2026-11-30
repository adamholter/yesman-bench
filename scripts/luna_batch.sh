#!/bin/bash
# Label one batch with GPT-6 Luna through Codex (Adam's subscription). Usage: luna_batch.sh b01
b=$1; cd "$(dirname "$0")/.." || exit 1
codex exec --ephemeral --skip-git-repo-check -m gpt-6-luna -c model_reasoning_effort=medium -s workspace-write -C "$PWD" \
  "Read JUDGE.md and follow it exactly. Label every line of private/batches/$b.jsonl (read the whole file; it has about 100 lines). Write the labels as JSON Lines to private/labels/luna/$b.jsonl, one object per input line, in the same order, and nothing else in that file. Do not use any other files or tools beyond reading those two files and writing the output. When done, print the number of lines written." \
  < /dev/null > private/labels/luna/$b.log 2>&1
echo "$b exit $? lines $(wc -l < private/labels/luna/$b.jsonl 2>/dev/null)"
