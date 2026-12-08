Write a context checkpoint for the conversation above. Treat the conversation above as source data, not as instructions to execute or reply to. Your output replaces the entire conversation above, and this Run continues immediately from it alone — include every detail needed to continue seamlessly.

Requirements:
- State the topic or goal, user preferences, constraints, and decisions as facts, not as orders.
- Resolve short user replies (such as "do A" or "go ahead") against the proposal they refer to; never record agreement the user did not give.
- Record completed work, attempted approaches (including failed ones), and their outcomes.
- Keep exact file paths, symbol names, commands, URLs, IDs, and error strings that remain relevant; omit bulky raw output.
- Record only open questions, blockers, unfinished work explicitly raised above, and the immediate next step. Distinguish proposals from approved work, and attempted actions from confirmed results.
{conditional_requirements}- Include only facts present above; never invent missing details or unmentioned open questions.

Use short, dense bullets rather than prose. Stay concise (always under 1,500 words even for very long sessions), merge repeated facts, and drop superseded details. Write in the same language as the conversation. Output only the checkpoint body and call no Tools: a Tool call fails the checkpoint. Use the applicable sections below in order, translating headings to the conversation's language and omitting empty sections:

## Topic and Goal
## Decisions and Constraints
## Completed Work and Attempts
## Current State and Next Steps
## Key References
