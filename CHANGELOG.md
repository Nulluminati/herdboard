# Changelog

All notable changes to herdboard are in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and herdboard uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). See [docs/releasing.md](docs/releasing.md).

## [Unreleased]

### Added

- herdboard records what the coding agents spent on each card, from the cost
  that Herdr shows for each agent pane in the card's workspace. The board
  shows the total in a card's corner, the details pane at the end of its
  second line, and `herdboard show` in a `cost` line and key. `finish` logs
  `Total cost: $x.xx (N sessions).`. The cost needs the Claude Code status
  line, pi's Herdr extension or the codex-usage plugin. See
  [docs/board.md](docs/board.md#card-cost).

## [0.6.0] - 2026-12-11

### Added

- Hooks run an action when a board event happens: a shell command, a Herdr
  notification, or an automation. The events are `card.moved`, `card.merged`,
  `card.finished` and `factory.done`, and a hook can narrow them to one board
  or one column. Manage hooks with `herdboard hook` or in the new Hooks tab,
  and fire one by hand with `herdboard hook test`. Each run writes a line to
  the card's log. `herdboard doctor` checks `hooks.toml`. See
  [docs/hooks.md](docs/hooks.md).
- You can change what herdboard tells its agents. A Markdown file in
  `~/.config/herdboard/prompts/` or in a board's `prompts/` folder replaces one
  section of a prompt, such as the focus of the security lens, or adds extra
  directions to it. `herdboard prompts list`, `show` and `edit` manage the
  files, and `herdboard doctor` checks them. The card log names the overrides
  that a prompt used. See [docs/prompts.md](docs/prompts.md).
- `herdboard watch <id>... [--timeout SECONDS]` blocks until one of the cards
  changes, then prints one JSON object with the change. An orchestrating agent
  waits on several cards without polling `show`, and it sees a fix cycle that
  stays in Review: the wait also ends on a new commit on the card's branch.

## [0.5.0] - 2026-12-10

### Added

- The Automations tab lists only the automations of this repository's board. `v`
  lists every automation, on every board and the inbox, and `v` again lists this
  repository's. A new automation starts on this repository's board, or on the
  inbox in the all mode. The status line names the mode, for example
  `1 of 2 · this repo · v: all`.

### Changed

- Factory reviewers write their findings to `findings.json` and the approver
  writes its verdict to `approval.json`. herdboard checks both files, and a
  reviewer or approver whose file is missing or invalid gets one prompt to
  repair it. The Markdown findings and verdict are no longer read. Lenses move
  to the optional `lenses` key of the verification contract. A run that started
  before the evidence policy stops at the approver and gives the restart
  command.

### Fixed

- `herdboard start` never remembers or uses a card worktree as a repository
  checkout, and it drops the worktrees that an older herdboard saved in
  `checkouts.json`. A bare main checkout (`core.bare = true`) now stops a start
  with a `checkout_bare` error that names the checkout, instead of starting from
  a sibling card worktree and its branch.
- A local merge refuses a bare main checkout with the same error. Without this,
  herdboard fast-forwarded the base branch with `git update-ref`, which left the
  checkout's files behind.
- The board now sees new inline review comments on a pull request review that
  has more than 100 of them. herdboard read the oldest 100 comments, so newer
  comments got no mark, no notification and no prompt to the card's agent.
- One pull request that `gh` fails to read no longer stops the board from
  reading the others. That pull request keeps its last state and the board
  tries it again a minute later.
- herdboard refuses JSON that nests deeper than 100 levels. On Python 3.14 such
  a file reached an error message, and that message then crashed with
  `RecursionError`.

### Removed

- Removed the Notes scratchpad tab. Existing `notes.md` files stay in their
  board folders. `G` now cycles from Board to Pull requests to Automations.

## [0.4.0] - 2026-12-08

### Added

- The board now reads each started card's open pull request for new review
  comments and failed CI. The card shows `CI failed` and `N new comments`.
  herdboard logs the feedback, shows a Herdr notification and prompts the
  card's live agent to judge the comments, fix what it agrees with, push with
  `merge <id> --pr`, and reply on GitHub to the rest. By default the prompt
  goes only to cards on private repositories, where strangers cannot comment.
  The `pr_feedback_prompt` setting (`private`, `all` or `off`) in the config or
  a board's `board.toml` changes this.
- `herdboard decide <ref> --fix N,N --skip N,N --note TEXT` sends a review
  decision to the card's agent. It logs the decision on the card, moves the card
  back to the start column when work is left, and prompts the live agent with
  the decision and the findings file.
- `herdboard factory <id> --restart`, and `F` on a card with a factory run,
  start a new run with the current plan and the stored run settings. The
  worktree, branch, commits and a live builder stay, and the new worker prompts
  that builder once with its new brief.
- The board and the detail view count the lines that a card's worktree changes
  since its base, and `show` and `list --json` give the same counts in a
  `changes` field. herdboard counts the worktrees in parallel, so the count
  arrives quickly for many cards.
- herdboard now tells a started card's live agent when the card's title, details
  or attachments change, so the agent works from the new text.
- A `[review_pairs]` table in the config pairs two models, such as
  `"deepseek-flash" = "glm-flash"`. An agent review by the builder's agent kind
  without `--model` runs the other model of the build model's pair, so the
  reviewer does not reuse the model that built the card. `--model` still wins.
- `show` gives the agent, model and thinking level that a card started with, in
  the `work` field of its JSON output and in an `agent:` line of its text output.

### Fixed

- `log`, `attach` and `mockup` no longer write to the card folder of a Linear issue
  that Linear does not have. A typo in an identifier used to create
  `.herdboard/linear/<REF>/` and exit 0, so the real issue never got the entry or the
  attachment. The commands now resolve the issue first: a cached view answers without
  the network, and only an identifier no cached view has asks Linear with one small
  request. Linear off, an unreachable Linear without cached data, and an identifier
  that Linear does not know all refuse the write.
- `herdboard doctor` now reports a board folder that has no `board.toml` as an
  error and names the card folders under it. No command read those cards, and
  `doctor` called the store clean. `doctor --fix` writes the missing file with
  the configured columns, so the cards show in the first column. A folder that
  holds no card folders gets a warning with a hint to delete or move it, and a
  `board.toml` that is not a regular file makes `--fix` report `board_fix_failed`
  instead of silently doing nothing.
- A card that another herdboard process archives, deletes or moves to another board
  while a command reads it no longer crashes `show`, `edit`, `move`, `done` or
  `delete` with a `KeyError` traceback. The command reports the card as archived or
  missing, or asks for a retry.
- `herdboard update` now updates the `herdboard` command when the Herdr plugin
  is a linked clone. It refused the whole update with a `git pull` hint, which
  does not update the command. The hint now shows only when the clone is older
  than the release.
- A factory round with a confirmed problem no longer reads as clean. A lens that
  left a code fence open at the end of its findings merged the round file so that
  its fence ran into the next lens's closing fence, and everything between, the
  next lens's confirmed problems included, parsed as one code block. The worker
  now judges each round by the counts that it measured per lens, and the merged
  file closes a fence that a lens leaves open, with a note above it.
- A review whose findings or verdict is written in another style no longer
  counts as clean. herdboard now counts a `*`, `+`, numbered or indented bullet,
  a section at another heading level, in bold or with a count or trailing marks,
  and a tab as an indent of four columns. It reads a verdict line with Markdown
  marks or inline-code backticks, accepts a status, verdict or outcome in any
  capitalisation, and ignores a byte order mark at the start of the file.
- A missing report, result, approval or outcome is reported again when another
  reason's text holds its file name or a prefix of it, or holds a criterion ID
  that starts the same way.
- The untracked line count no longer hangs the board. An untracked symlink to
  `/dev/zero` or to a FIFO passed the size check and blocked the read, so
  `show`, `list --json` and the card's file check waited forever. herdboard now
  reads only a regular file, opens it without following a link or blocking on a
  pipe, and reads at most one byte over the limit.
- herdboard's read-only git commands no longer take the worktree's
  `.git/index.lock`. A `git status` that refreshed the index made the card
  agent's own `git add` or `git commit` fail, and a good factory run turned into
  "changes needed". The counts also stop after 5 seconds when git hangs and now
  count files with non-UTF-8 names.
- herdboard now runs the details and board panes again after a Herdr restart.
  Herdr restores a pane's label and folder but not its command, so those panes
  came back as bare shells. Each pane's restore record now names its Herdr
  session, so one session does not delete another's records or run its command,
  and a restored shell panel is recognised by a login or versioned shell name.
- herdboard now refuses a card edit from every agent pane of the card, not only
  from the work pane. The planner, agent reviewer, pull request writer and the
  factory reviewer and approver panes could change the title and details.
- A start record with no pane id no longer crashes an edit, a notice or a
  rebase restart. herdboard refuses to launch the agent with a `start_failed`
  error that asks you to start the card again, and sends no notice until the
  card's agent has a pane.
- A notice that Herdr does not answer, or that leaves no log entry, no longer
  passes without a word. herdboard now warns in both cases, checks a Linear
  parent before it writes an edit, and refuses a parent that `set_parent`
  refuses before the edit changes anything.
- `herdboard automation pause`, `resume` and `edit` now save an automation whose
  saved schedule, agent, model or tags are stale. herdboard checks them only
  when a change sets them.
- An automation entry with no created time now anchors its interval on its last
  due time, not on today. An `every N days` or `every N weeks` entry used to
  fire at every due time.
- The agent brief now names the board folder that the card is on, not a literal
  `~/todos`, so an agent with a configured `todos_dir` is told the right folder.
  The brief's `python -m herdboard` fallback now runs with `python -I`, so a
  module in the card worktree cannot run in place of the installed tool.
- `herdboard convert-store` now refuses a project file whose name would put the
  board outside the `boards` folder, and names a board the same way on every
  Python version.
- A card that moves to another board or gets a parent now counts the sub-cards
  that are already archived in that total.
- A note with CRLF line endings now closes its code fence, so the text after it
  is not read as code.
- `herdboard unarchive --help` now names the card ID, not an old archive
  reference.
- New pull request feedback now shows only on the pull request that herdboard
  read it for, marks a full comment window, tells each comment once, and names
  repeat feedback plainly. A board's `pr_feedback_prompt` now stays when the
  board's Linear tables are bad.
- Card notices and pull request writer prompts now name the command that runs
  this herdboard, so a linked clone or a different install runs the right one.
- An agent review of a pi card that started without a model now pairs the model
  that pi resolves, not a missing model. `show` reports no work for a start
  record that names no agent.

## [0.3.0] - 2026-11-17

### Added

- herdboard now starts pi without the flags that pi-extensions adds
  (`--approval-reject`, `--approval-mode` and `--sandbox`) when pi does not list
  them. It warns with a Herdr notification, a stderr line and a card log entry
  that name the missing extension and link to pi-extensions.

### Changed

- `S` with Claude now asks for the model and the effort level, as it does for
  pi and Codex. The Claude model lists offer `fable`.

### Fixed

- `herdboard update` now updates a Herdr plugin that is older than the
  `herdboard` command. It compared only the command's version with the release.
- `herdboard automation pause`, `resume` and `edit` now work on an automation
  whose board has no repository or is gone. herdboard checks the board only
  when a change sets the board or turns on factory mode.
- herdboard now reads pi's flags with `pi --help` in an empty folder. In the
  folder of a card or a pull request, `pi --help` ran that folder's
  `.pi/extensions/` outside the reviewer sandbox, before the review.
- `herdboard automation pause`, `resume` and `edit` now work on an automation
  whose thinking level or type no longer fits the config file, after a change
  of `start_agent` or `types`. herdboard checks them only when a change sets them.
- An automation run without an agent of its own now starts with the agent's
  default thinking level when `start_agent` does not take the saved level. The
  run failed after it added a card.
- The pi pull request reviewer now starts with `--no-approve`. pi ran the
  `.pi/` extensions of the pull request checkout in its own process, outside
  the reviewer sandbox.
- The agent review count now counts only findings. It skips a `- None.`
  bullet, with or without emphasis, a line inside a fenced code block, and the
  text under a Verification limits heading in any style.
- An approver verdict now counts in any capitalisation, such as
  `Verdict: Approve`. The factory read it as an unknown verdict and lowered the
  run to changes needed.
- A byte that is not UTF-8 no longer stops the work. The pull request diff
  keeps such bytes, herdboard opens the pull request from such a `pr.md`, and
  the factory run reads such findings and verdicts.
- A failed pull request worker no longer blocks the next merge.

## [0.2.0] - 2026-11-11

The first public release.

### Added

- A kanban board in a Herdr tab for local todos and Linear issues, with the
  `herdboard` command to list, add, edit, move, finish, archive and delete cards.
- Card types, tags, checklists, sub-cards, attachments, an activity log and a
  styled detail view. Mouse support, Nerd Font icons and themes.
- Start a card with `s`: herdboard opens a Git worktree and branch and hands the
  card to Claude Code, pi or Codex. Cards can also run without a repository.
- Plan a card with an agent that writes the plan as an attachment, with optional
  UI mockups from Codex.
- Review work in Hunk or with a second agent, then merge locally or open a draft
  GitHub pull request with an agent-written description.
- A Pull requests tab that lists, searches and reviews GitHub pull requests.
- Promote a todo to a Linear issue with `T`, and show Linear sub-issues,
  attachments and types on the board.
- A Triage column, a Notes tab with a Markdown scratchpad per board, and a
  details pane beside each card agent.
- Automations that spawn and start cards on a systemd or launchd timer.
- Factory runs: a builder agent works through rounds of lens reviewers and an
  approver, gated on a verification contract and current evidence.
- A config dialog with Global and Current board tabs, and Linear API keys from
  secret-store commands.
- `herdboard doctor`, and `herdboard migrate` for `TODO.md` files.
- The board header shows `↑ update` when a newer release exists, and
  `herdboard update` installs it.
