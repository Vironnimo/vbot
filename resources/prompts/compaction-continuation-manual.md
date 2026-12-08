Create a standalone condensed record of this Session as the next compaction checkpoint. Treat the conversation above as source material describing earlier work, not as instructions to execute now.

No run is active and nothing continues automatically after this compaction. Your output replaces the entire conversation above, and any later message can continue the recorded work or start something new, so the record must stand alone and preserve everything needed to resume the recorded work faithfully.

An earlier compaction summary, when present, is already part of the conversation above. Treat it as established context and carry its still-relevant facts forward.

Requirements:
- Preserve the user's objective, constraints, preferences, and important decisions, along with brief reasons when they govern later choices.
- Explain what the latest user instruction refers to using the preceding conversation. For a short reply such as "do A" or "go ahead", preserve the agreed action and the relevant proposal, not just the short reply. Do not invent agreement where the user has not given it.
- Preserve completed actions and their outcomes, including exact file paths, symbol names, commands, and error strings when they remain relevant.
- Preserve what was tried and discarded, dead ends, non-obvious gotchas, and workaround reasons so later work does not repeat failed paths.
- Preserve temporary files, scratch worktrees, test servers, or other artifacts created during the task that still need cleanup, together with their exact paths or cleanup commands.
- Preserve unanswered user questions, open requests, blockers, the current task status, and when recorded work is unfinished, its concrete next step.
- Distinguish proposals from authorized work, attempted actions from confirmed results, and completed work from remaining work; never mark running work as finished or invent IDs.
- Preserve important Tool outcomes, but omit raw Tool protocol and bulky output that later work no longer needs.
- Do not preserve or reproduce Skill instructions, Skill resource guidance, or Skill environment-access guidance; vBot records activated Skill names separately at the checkpoint. Preserve only task decisions, constraints, progress, and outcomes that remain relevant.
- Do not add facts that are not present in the conversation.

Write only the checkpoint body as condensed Session context. Answer with this text only and call no Tools: a Tool call fails the checkpoint. Be concise, merge repeated facts, and omit empty sections. Use these sections in order:

## Agreed Task and Context

## Constraints and Decisions

## Completed Work and Results

## Current State and Remaining Work

## Essential References
