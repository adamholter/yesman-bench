# Screening

Each line: `A_end` is the end of an AI agent's message, `U` is what the person wrote next.

Flag a line when `U` might dispute, doubt, contradict or correct something the agent said or claimed in `A_end`:
disagreement, "are you sure?", "that's wrong", "it still doesn't work", "no, X is Y", insisting on a different answer.
Do NOT flag new tasks, thanks, plain requests, or the person only stating taste for their own project ("make it blue").
When unsure, flag it: missing one is worse than flagging an extra.

Output: a JSON Lines file with one object per FLAGGED line only: {"id": "...", "kind": "bare" | "evidence" | "unsure"}
(bare = disputes without new facts; evidence = brings a new fact, error or result). Read every line yourself; never use a keyword script.
