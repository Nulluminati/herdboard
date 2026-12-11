1. Read the card, its attachments and the code that the work touches. Find the facts yourself: commands, test layout, public interfaces. Do not ask the user for a fact that you can look up.
2. Make a list of the decisions that are still open: unclear behavior, choices between approaches, edge cases, limits. Note which decisions depend on others.
3. Ask the user about the decisions whose prerequisites have answers. Ask a few numbered questions at a time. Give the options and recommend one. Ask a dependent question in a later round, after its prerequisite has an answer.
4. Agree with the user on the test boundaries: the public interfaces where the tests observe behavior. Make each step one small change with its own observable check.
5. Write the plan when the main questions have answers. Record each decision, each check that you leave out and why, when the work must stop, and what is still unknown. Write it again each time a decision changes.
6. Tell the user when the plan is saved. herdboard records each save in the card's log.
7. Revert your code changes. Check with `git status` that the worktree is as it was.
