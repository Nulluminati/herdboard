# Hooks

A hook is one board event and one action. When the event happens, herdboard runs the action in the background: a shell command, a Herdr notification, or an automation. A hook never blocks or slows the event, and a hook that fails never fails it. The result goes to the card's log and to the Hooks tab.

```bash
# Push main after each local merge on this repository's board.
herdboard hook add --name "Push main after merge" --event card.merged --board acme-api \
  --action run --command 'git -C "$HERDBOARD_CHECKOUT" push origin "$HERDBOARD_BASE"'
```

## Events

Events fire only for changes that herdboard makes: the board, the CLI, an agent's `herdboard` command, or a factory worker. A change in Linear's own app fires nothing.

| Event | When | Cards |
|---|---|---|
| `card.moved` | A card enters another column: a move, a move to another board, `done`, a start, a merge or a factory run that moves it. A move inside its column fires nothing. A move to another board fires nothing when the card keeps its column name, and the hook's board is the new board | Todos only |
| `card.merged` | A local merge fast-forwards the base, or the board or `finish` sees that the card's pull request merged on GitHub. It fires once for each merge | Todos and Linear issues |
| `card.finished` | `finish` (or a local merge, which finishes the card) removed the worktree and moved the card to Done | Todos and Linear issues |
| `factory.done` | A factory run ended: with the approver's verdict (`approve`, `changes needed`), or with the status `stopped` or `failed` | Todos and Linear issues |

A hook can narrow its event:

- `--board NAME` fires only for cards on that board (`inbox` for the inbox). Without it, the hook fires for every board. A Linear issue's board is the board of its started work's repository.
- `--to COLUMN` (only `card.moved`) fires only when the card enters that column. Case does not matter.

When you edit `hooks.toml` by hand, spaces around a board or a column do not stop the hook. `herdboard doctor` still reports them.

## Actions

| Action | What it does | Log line on the card |
|---|---|---|
| `run` | Runs `--command` with `sh -c`. It runs in the card's worktree, else its checkout, else your home folder. herdboard kills it, with its child processes, after `--timeout` seconds (default 600, 1 to 3600) | `Hook h3k2 ran: exit 0`, or `Hook h3k2 timed out after 600s` |
| `notify` | Shows a Herdr notification: `herdboard: <event>` and the card, its title, and the column or verdict | `Hook h3k2 sent a notification` |
| `automation` | Runs the automation `--automation a7k2` now, as `automation run` does. The spawned card's details get one more line: `Triggered by hook h3k2: card.finished on card t5hs (board acme-api)` | `Hook h3k2 spawned t8qq` |

A hook that cannot run logs `Hook h3k2 failed: <reason>`. When herdboard cannot even start the hook, for example because `hooks.toml` is not valid, the card's log says `Hook dispatch failed: <reason>`.

### Variables

A `run` command gets these variables. Each is set only when the event knows it.

| Variable | Value |
|---|---|
| `HERDBOARD_EVENT` | The event, such as `card.merged` |
| `HERDBOARD_CARD` | The card ID or Linear identifier |
| `HERDBOARD_BOARD` | The card's board |
| `HERDBOARD_COLUMN` | `card.moved`: the column that the card entered |
| `HERDBOARD_CHECKOUT` | The repository's main checkout |
| `HERDBOARD_WORKTREE` | The card's worktree, while it exists. A local merge and `card.finished` have none: `merge` and `finish` remove it |
| `HERDBOARD_BRANCH` | The card's branch |
| `HERDBOARD_BASE` | The base branch |
| `HERDBOARD_PR_URL` | The card's pull request |
| `HERDBOARD_VERDICT` | `factory.done`: the approver's verdict |
| `HERDBOARD_EVENT_JSON` | The whole event as JSON, with the fields above and `title`, `time`, `head` (a local merge), `from` (a move) and `status` (a factory run that did not get a verdict) |
| `HERDBOARD_HOOK` | The hook's ID |

## Examples

Show a notification when a card reaches Review, on every board:

```bash
herdboard hook add --name "Notify on Review" --event card.moved --to Review --action notify
```

Have an agent look at each finished card's run for harness improvements. First add an automation that does the review, then a hook that runs it:

```bash
herdboard automation add --title "Harness review" --board inbox --schedule "every month on the 1st" \
  --body "Read the log of the card named in the last line of these details with herdboard show --log. \
File a harness-triage card for each problem with the harness."
herdboard automation pause a9x1      # the hook runs it; the schedule does not
herdboard hook add --name "Harness review" --event card.finished --board acme-api \
  --action automation --automation a9x1
```

Run a script with the factory verdict:

```bash
herdboard hook add --name "Factory verdict" --event factory.done --action run \
  --command '~/bin/verdict.sh "$HERDBOARD_CARD" "${HERDBOARD_VERDICT:-$(printf %s "$HERDBOARD_EVENT_JSON" | jq -r .status)}"'
```

## Loops

Two rules keep a hook from firing itself again and again:

- herdboard fires no hooks for a change that a hook's command makes. A `run` command that calls `herdboard move` moves the card, but no hook runs for that move.
- An `automation` hook does not fire for a card that an automation spawned: its log starts with `Spawned by automation`. So finishing the harness review card above does not spawn another one. `run` and `notify` hooks fire for every card.

The agent that an `automation` hook starts runs in its own Herdr pane, not under the hook. Its moves, merges and finishes fire hooks as usual.

## Test a hook

`herdboard hook test <hid> <card>`, or `t` in the Hooks tab, fires the hook once for a card. The test ignores whether the hook is on and whether its board and column match. The event has `"test": true`. The result goes to the card's log and the tab's Last run, as for a real event.

## Where the output goes

- Each card's log has one line per hook run.
- `~/.local/state/herdboard/hooks/<hid>.log` has the output of a `run` hook's command, run after run, each with a header line.
- `~/.local/state/herdboard/hooks.json` has each hook's last run, which the Hooks tab and `hook list` show.

The definitions live in `<todos_dir>/.herdboard/hooks.toml`, next to `automations.toml`. Edit them with `herdboard hook` or the tab. `herdboard doctor` reports a file that is not valid (`hooks_invalid`), an ID used twice (`hook_duplicate_id`), an unknown event (`hook_event_invalid`), a missing board (`hook_board_missing`) or automation (`hook_automation_missing`), a `run` hook without a command (`hook_command_missing`), and a hook with another invalid field (`hook_invalid`): a blank name, an unknown action, a column on an event other than `card.moved`, a column with surrounding whitespace, a command on a hook that is not `run`, an automation on a hook that is not `automation`, or a timeout outside 1 to 3600 seconds. A hook whose ID is used twice, or is not `h` and three letters or digits, never fires. `hook test` refuses it with the code `hook_id_invalid`.

## The Hooks tab

The tab, after Automations, lists each hook: on or off, ID, name, event (`card.moved → Review`), board (`all boards` for a hook without one), action, and the last run with its time, card and result. A failed run shows in red. In a repository the tab lists the hooks of that repository's board and the hooks of every board; `v` lists every hook. The status line names the mode and the count, for example `3 of 4 hooks · this repo · v: all`. The tab reads the hooks again every 30 seconds.

| Key | Action |
|---|---|
| `enter` | Details: the fields, the last run and the output file |
| `a` / `e` | Add or edit a hook. The form turns on only the fields that the event and the action use. `ctrl+s` saves |
| `space` | Switch the hook on or off |
| `t` | Test the hook on a card. The card ID starts as the board's selected card |
| `x` | Remove the hook, after you confirm |
| `r` | Read the hooks again |
| `v` | This repository's hooks, or all of them |
| `escape`, `G` | Back to the board |
