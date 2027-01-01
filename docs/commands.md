# Commands

| Command | Action |
|---|---|
| `herdboard board [--view NAME] [--project NAME]` | Open the board |
| `herdboard list [--view] [--project NAME] [--board] [--column] [--source todo\|linear] [--archived]` | List cards. `--archived` lists the archived todos |
| `herdboard add "title" [--body TEXT \| --body-file PATH] [--type NAME] [--tag NAME]... [--due YYYY-MM-DD] [--board] [--column] [--position top\|bottom] [--parent ID]` | Add a todo. Default board: the parent's board, else the repository board, else the inbox |
| `herdboard add --linear "title" [--body TEXT \| --body-file PATH] [--type NAME] [--team] [--project] [--label] [--column] [--state]` | Create a Linear issue assigned to you. In a repository with one linked project, that project and its labels are the default |
| `herdboard show <id> [--log]` | Show a card, its attachments and its last 10 log entries. `--log` shows them all |
| `herdboard watch <id>... [--timeout SECONDS]` | Block until one of the cards changes its column, text, attachments, archive state, activity log or branch commits. Print the change and exit 0. `--timeout` stops the wait with `"reason": "timeout"`. Linear issues are not watched |
| `herdboard move <id> <column> [--position top\|bottom] [--state]` | Move a card to a column |
| `herdboard move <id> --up\|--down` | Move a todo up or down in its column |
| `herdboard move <id> [column] --board NAME` | Move a todo, with its card folder, to another board. A started card cannot move. A parent with sub-cards cannot move, also when a sub-card is archived |
| `herdboard done <id> [--state]` | Move a card to its board's done column |
| `herdboard edit <id> [--title] [--body \| --body-file] [--tag NAME... \| --no-tags] [--due YYYY-MM-DD \| --no-due] [--parent ID \| --no-parent] [--type NAME \| --no-type] [--no-notify]` | Change a todo's title, details, tags, due date, parent or type. `--tag` replaces the tags. `--body ""` removes the details. A change of the title or details sends the card's running agent a prompt to read the card again; `--no-notify` sends none |
| `herdboard log <id> "text"` | Add an entry to the card's activity log |
| `herdboard attach <id> FILE [--name NAME] [--no-notify]` / `attach <id> --remove NAME [--no-notify]` | Add a file to the card's attachments, or remove one. The card's running agent gets a prompt about the change; `--no-notify` sends none |
| `herdboard mockup <id> PROMPT... [--image FILE]... [--quality Q] [--no-show]` | Make UI mockup drafts with Codex, one per prompt (four at most), and show them in a pane |
| `herdboard details <id>` / `details --open [<id>] [--pane ID]` | Show the card's compact status, the view of the [details pane](work-on-a-card.md#details-pane); or open that pane in Herdr |
| `herdboard plan <id> [--agent claude\|pi\|codex] [--model] [--thinking] [--repo] [--no-repo] [--new-repo [PATH]] [--checkout PATH] [--base BRANCH]` | Plan the card with an agent in a tab in its worktree, or in its card folder when it has no repository |
| `herdboard restore-panes` | Run the details view and the board again in the panes that Herdr restores as shells. Herdr runs it at startup |
| `herdboard sidebar-refresh` | Report the Herdr sidebar tokens of the started cards again. Herdr runs it at startup and when it finds an agent |
| `herdboard record-cost [--workspace ID]` | Record the [agent cost](board.md#card-cost) of the started cards from Herdr's cost tokens. With `--workspace`, only the card whose start record names that workspace. Herdr runs it when an agent pane in a started card's workspace changes state |
| `herdboard delete <id> [--yes]` | Delete a todo: its card folder, with its log and attachments. A started card cannot be deleted |
| `herdboard archive <id>` / `archive --done [--board NAME]` | Move a todo to its board's archive, or every card in the done column |
| `herdboard unarchive <id> [--yes]` | Move an archived todo back to its board's done column. `--yes` also moves an archived parent back without a question |
| `herdboard start <id> [--agent claude\|pi\|codex] [--model] [--thinking] [--no-agent] [--repo] [--no-repo] [--new-repo [PATH]] [--checkout PATH] [--base BRANCH] [--factory [--rounds N \| --preset NAME]]` | Start work on a card. Without a repository: `--no-repo` runs it in a card folder, `--new-repo` creates a repository first. `--factory` starts a [factory run](factory-runs.md) |
| `herdboard factory <id> [--stop \| --restart]` | Show a card's factory run, stop it, or restart it with the card's current plan and the same settings ([restart a run](factory-runs.md#restart-a-run)) |
| `herdboard review <id> [--human \| --agent \| --both] [--reviewer claude\|pi\|codex] [--model] [--thinking]` | Review a started card's work |
| `herdboard decide <id> [--fix N,N] [--skip N,N] [--note TEXT]` | Log your decision on an agent review and send it to the card's agent. With findings to fix or a note, the card moves back to the start column. See [Decide on an agent review](work-on-a-card.md#decide-on-an-agent-review) |
| `herdboard merge <id> [--local \| --pr] [--rewrite] [--force]` | Merge the card branch, or open a draft pull request. On a branch with an open pull request, `--pr` pushes the new commits |
| `herdboard pr-sync <id> [--fetch]` | Push the card branch, then replace the open pull request's title and description with `pr.md`. `--fetch` writes the GitHub text to a new `pr.md` instead, and changes nothing |
| `herdboard finish <id> [--force]` | Remove a merged card's worktree and branch, and move it to Done |
| `herdboard board --prs` | Open the board on its pull request list |
| `herdboard prs [--search TEXT] [--page N]` | List the open GitHub pull requests of the repository, 50 to a page, with review markers. `--search` takes GitHub search words and qualifiers |
| `herdboard pr-review <N> [--agent claude\|pi\|codex] [--model] [--thinking]` | Have an agent review PR `N` in its own workspace, with notes in Hunk. The defaults are `start_agent` and `start_model` |
| `herdboard pr-review-refresh <N>` | Fetch the PR's new commits, and open Hunk again with the old notes |
| `herdboard pr-review-go <N>` | Go to the PR's review workspace |
| `herdboard pr-review-finish <N> [--force]` | Close the review: the workspace, the worktree and `pr/<N>`. `--force` also drops your unsent notes and worktree changes |
| `herdboard promote <id> [--team] [--project] [--state]` | Turn a todo into a Linear issue |
| `herdboard link <project> [--label NAME] [--remove]` | Link the repository board to a Linear project |
| `herdboard pin <ENG-123> [--repo BOARD\|PATH] [--remove]` | Pin a Linear issue to a repository board, or remove the pin |
| `herdboard search <term>` | List the open Linear issues of your teams that match, or one issue by identifier |
| `herdboard init` | Create the board for the current repository |
| `herdboard migrate <TODO.md> [--board] [--yes]` | Convert a free-form `TODO.md` into cards |
| `herdboard doctor [--fix] [--offline]` | Check the boards, the config, Linear, the automations, the hooks, the prompt files and the state files |
| `herdboard prompts list\|show\|edit [NAME] [--board NAME \| --global]` | List, show or edit the [prompt overrides](prompts.md) of a board or of every board |
| `herdboard update` | Install the latest herdboard release, for the Herdr plugin and the `herdboard` command, when either is older. Only a GitHub install of the plugin updates. With a linked clone, it updates only the command; run `git pull` in the clone for the plugin |
| `herdboard convert-store [--dry-run]` | Convert the old Markdown boards to board folders, once. See [Convert old boards](files.md#convert-old-boards) |
| `herdboard automation list` | List the automations, with the next due time and the last run |
| `herdboard automation add --title T --schedule S [--board] [--body \| --body-file] [--type] [--tag ...] [--agent] [--model] [--thinking] [--may-merge-prs] [--factory [--factory-preset NAME]]` | Add an automation. Default board: `inbox`. `--agent` is claude, pi or codex; `--thinking` takes the agent's levels |
| `herdboard automation edit <aid> [the add options] [--no-merge-prs] [--no-factory]` | Change an automation. `--tag` replaces the tags; an empty `--type`, `--agent`, `--model`, `--thinking` or `--factory-preset` clears it |
| `herdboard automation remove <aid> [--yes]` | Remove an automation. Its cards stay |
| `herdboard automation pause\|resume <aid>` | Stop or restart the scheduled runs |
| `herdboard automation run <aid>` | Spawn and start one card now |
| `herdboard automation plan <aid> [--agent] [--model] [--thinking]` | Plan the automation with an agent |
| `herdboard automation attach <aid> FILE [--name]` / `attach <aid> --remove NAME` | Add or remove an automation attachment |
| `herdboard automation tick` | Spawn and start the due runs (the timer runs it) |
| `herdboard automation timer install\|remove\|status` | Set up, remove or check the timer that runs the tick |
| `herdboard hook list` | List the hooks, with the last run of each |
| `herdboard hook add --name N --event E --action A [--to COLUMN] [--board] [--command] [--automation <aid>] [--timeout S]` | Add a hook. Events: `card.moved`, `card.merged`, `card.finished`, `factory.done`. Actions: `run` (needs `--command`), `notify`, `automation` (needs `--automation`). See [Hooks](hooks.md) |
| `herdboard hook edit <hid> [the add options]` | Change a hook. An empty `--to` or `--board` clears it. A new event or action clears the fields that it does not use |
| `herdboard hook remove <hid> [--yes]` | Remove a hook |
| `herdboard hook on\|off <hid>` | Switch a hook on or off |
| `herdboard hook test <hid> <id>` | Fire a hook once for a card, whether it is on and its filters match or not |

- `<id>` is a todo ID (`t7k2`) or a Linear identifier (`ENG-123`). `<aid>` is an automation ID (`a7k2`). `<hid>` is a hook ID (`h3k2`).
- Every command takes `--json`, `--config FILE` and `-C DIR` (run as if in `DIR`).
- With `--json`, output goes to standard output as JSON. An error has the form `{"error": {"code": "…", "message": "…"}}`. The skill lists the error codes.
- In `show --json` and `list --json`, each card's `changes` gives the lines that its worktree changes since its branch left the base: `{"added": 12, "removed": 3, "files": 4}`. The count includes the uncommitted edits and the untracked text files. It is `null` for a card without a worktree, a card without a repository, or when Git fails. Other commands give `null`.
- `show --json` gives `cost`: `{"total": 4.21, "sessions": [{"pane", "session", "agent", "cost", "seen"}]}`, the [agent cost](board.md#card-cost) recorded for the card. `total` is in US dollars, rounded to cents. It is `null` when no cost is recorded.
- Exit codes: 0 success, 1 user error, 2 conflict (the card changed, the lock is held, a rebase conflict), 3 Linear error.
- A command that asks a question in a terminal fails without a terminal or with `--json`. `delete --yes` and `migrate --yes` confirm without a question.

## Add card details

Use `add --body TEXT` to set details when you create a todo. Use `--body-file PATH` to read the details from a UTF-8 file. Do not use both options. Relative file paths start from the command directory (`-C`, if set).

```bash
herdboard add "Fix login timeout" --body "Check the retry limit"
herdboard add "Fix login timeout" --body-file docs/login.md
herdboard add --linear "Fix login timeout" --team ENG --body-file docs/login.md
```

With `--linear`, the body becomes the issue description. Started agents can create cards with details. They still cannot edit existing card titles or details.

## migrate

`herdboard migrate TODO.md` converts a free-form todo file. It reads Markdown and underlined headings, a plain line that ends with `:`, all common bullets, checkboxes, and tab or space indents.

- Each top-level item of a section becomes a card. Its deeper items become the card details.
- The section name becomes a tag: `Follow Ups:` becomes the tag `follow-ups`.
- A line that ends with `:` is a heading when a list item or a code fence comes after it before the next heading. Paragraph text between them does not change this. Otherwise the line is text.
- Text before the first card of a section becomes a card, as it does under a `#` heading.
- Open items go into the first column. Checked items go into the done column.
- A code fence stays in the details of the card above it. A fence before the first card of a section makes no card: the preview lists its lines as `skipped`.

herdboard shows the result and asks before it writes. The original file does not change.

## doctor

`herdboard doctor` reports problems with a level, a code and a fix when there is one. It checks:

- Boards and card files that do not parse, a `merge` or `pr_feedback_prompt` value in `board.toml` that is not valid, duplicate card IDs, and two boards with the same repository
- Board folders that have no `board.toml`, and the card folders under them that no command can read. A folder that holds no card folders gets a warning with a hint to delete or move it
- Cards that `board.toml` lists twice or does not list, listed cards without a folder, and the done column
- Old Markdown boards that `convert-store` did not convert yet, and config keys that herdboard no longer reads
- The config file, and Linear links, labels, pinned issues and the API key
- Sub-cards whose parent is missing
- Prompt files that herdboard does not read, that are empty, unreadable or not regular files, or that lose their form in a one-line prompt (see [Prompts](prompts.md#doctor))
- Automations whose runs fail: a bad schedule, a missing board, a board without a repository, another field that is not valid (see [Automations](automations.md#the-automations-tab)), or a factory automation without a valid `herdboard-verification` block
- Hooks that never fire, always fail or have a field that is not valid: a `hooks.toml` that is not valid, an ID used twice or not in the form `h3k2`, an unknown event or action, a column on an event other than `card.moved`, a column with surrounding whitespace, a timeout outside 1 to 3600 seconds, a missing board or automation, a `run` hook without a command, and a command or automation on the wrong action (see [Hooks](hooks.md#where-the-output-goes))
- Unfinished `promote` records, old start records and old checkout paths. A start record whose `worktree_path`, `pr_checked`, `steps_done`, `factory`, `agent_review` or `pr_write` value has the wrong type gets `state_invalid`
- Whether `herdr` and `gh` are on the path
- Whether `hunk` is on the path and has the `hunk-gh-review` extension. These are warnings: the board works without them

`--fix` repairs the card lists of `board.toml`: it removes a duplicate entry and an entry without a card folder, and adds a card folder that no column lists to the first column. It also writes a `board.toml` for a board folder that has none and holds card folders, with the configured columns and its cards in the first column. A folder that holds no card folders stays as it is, for you to delete or move. `--offline` skips the Linear checks. `doctor` never changes Linear.
