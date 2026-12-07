# Changelog

All notable changes to herdboard are in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and herdboard uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). See [docs/releasing.md](docs/releasing.md).

## [Unreleased]

### Added

- The board now reads each started card's open pull request for new review
  comments and failed CI. The card shows `CI failed` and `N new comments`.
  herdboard logs the feedback, shows a Herdr notification and prompts the
  card's live agent to judge the comments, fix what it agrees with, push with
  `merge <id> --pr`, and reply on GitHub to the rest. By default the prompt
  goes only to cards on private repositories, where strangers cannot comment.
  The `pr_feedback_prompt` setting (`private`, `all` or `off`) in the config or
  a board's `board.toml` changes this.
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
- A factory round with a confirmed problem no longer reads as clean. A lens that left a code fence
  open at the end of its findings merged the round file so that its fence ran into the next lens's
  closing fence, and everything between, the next lens's confirmed problems included, parsed as one
  code block. The worker now judges each round by the counts that it measured per lens, and the
  merged file closes a fence that a lens leaves open, with a note above it.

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
