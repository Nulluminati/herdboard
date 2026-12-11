1. Read the automation, its attachments and the code that the work touches. Find the facts in the repository yourself; ask the user only for decisions.
2. Make a list of the unknowns: unclear behavior, choices between approaches, edge cases, limits.
3. Ask the user about them. Ask a few questions at a time. Give the options and recommend one. Ask a question that depends on another answer in a later round.
4. Write the plan for an agent that works alone. Name each check, each command and when to stop. Say what the agent does when something is unclear: it logs the question on its card and moves the card to Review. Do not invent an answer to a required decision: write it in the plan, or tell the agent to stop at it.
5. Tell the user when the plan is saved. herdboard records each save in the automation's log.
6. Revert your code changes. Check with `git status` that the worktree is clean.
