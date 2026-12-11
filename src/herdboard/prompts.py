"""The parts of agent prompts that the user can change, without a code change.

A section is a named judgment part of a prompt, such as the focus of a review lens. Its default is a
Markdown file in the package folder `prompts/`, and an override file replaces it. Extra directions are
text that herdboard inserts into a prompt at a fixed place. Every prompt takes them.

Overrides live in two user-owned folders with the same relative paths, such as `lens/security.md` or
`review/extra.md`:

- global: `prompts/` next to the config file (normally `~/.config/herdboard/prompts/`)
- board: `<board folder>/prompts/`

A board section wins over a global one, which wins over the default. Extra directions stack: the global
text, then the board text. herdboard never reads prompts from a repository, a card worktree or a pull
request checkout: an agent writes the worktree and a stranger writes the pull request.

The parts of a prompt that herdboard parses (the findings, verification and approval formats, file paths,
card rules) are not sections, so no override can break a run.
"""

from __future__ import annotations

import stat
import sys
from importlib import resources
from pathlib import Path

from . import activity
from .config import config_path
from .identity import repo_identity
from .model import HerdboardError

# Every replaceable section, as `<prompt>/<section>`.
SECTIONS = (
    "plan/how-to-plan",
    "plan/how-to-plan-repoless",
    "plan/format",
    "automation-plan/how-to-plan",
    "automation-plan/how-to-plan-repoless",
    "review/focus",
    "review-repoless/focus",
    "lens/security",
    "lens/ux",
    "lens/ui",
    "lens/code",
    "pr-description/format",
    "pr-description/title",
    "pr-review/focus",
)
# Every prompt that takes extra directions, from `<prompt>/extra.md`. The lens reviews use `review`.
EXTRAS = (
    "plan",
    "automation-plan",
    "work",
    "review",
    "review-repoless",
    "approver",
    "factory-round",
    "pr-feedback",
    "pr-description",
    "pr-review",
    "mockup",
)
# Prompts that must stay one line: Herdr rejects line breaks in agent arguments.
ONE_LINE = frozenset({"factory-round", "pr-feedback"})
EXTRA_HEADING = "## Extra directions from the user"
EXTRA_PREFIX = "Extra directions from the user: "
LAYERS = ("global", "board")


class PromptError(HerdboardError):
    def __init__(self, message, code="prompt_unknown"):
        super().__init__(message)
        self.code = code


def names() -> list[str]:
    """Every name that an override file can have, without `.md`: the sections, then the extras."""
    return [*SECTIONS, *(f"{prompt}/extra" for prompt in EXTRAS)]


def global_dir(config_file: Path | None = None) -> Path:
    """The global override folder: `prompts/` next to the config file."""
    return config_path(config_file).parent / "prompts"


def board_dir(board: Path) -> Path:
    """The override folder of a board folder."""
    return board / "prompts"


def default_text(name: str) -> str:
    """The packaged default of a section."""
    if name not in SECTIONS:
        raise PromptError(f"No prompt section {name!r}")
    return _clean(resources.files("herdboard").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8"))


def _clean(text: str) -> str:
    """The text without blank lines at its start and end. A first line keeps its indent."""
    return text.rstrip().lstrip("\n")


def read_override(path: Path) -> str | None:
    """The text of an override file, or None when there is none. A file that cannot be read raises, and so
    does a path that is not a regular file, such as a folder or a named pipe: it is not opened."""
    try:
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode):
            raise PromptError(f"{path}: not a regular file", "prompt_invalid")
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise PromptError(f"{path}: cannot read the prompt file: {error}", "prompt_invalid") from error


class Prompts:
    """The sections and extra directions of one board's prompts, read when a prompt is built.

    `used` records each override that a prompt took, with its layers, for the card log."""

    def __init__(self, global_dir: Path | None = None, board_dir: Path | None = None):
        self.folders = {"global": global_dir, "board": board_dir}
        self.used: dict[str, list[str]] = {}

    @classmethod
    def defaults(cls) -> Prompts:
        return cls()

    def path(self, name: str, layer: str) -> Path | None:
        folder = self.folders[layer]
        return folder / f"{name}.md" if folder is not None else None

    def _read(self, name: str, layer: str) -> str | None:
        path = self.path(name, layer)
        return read_override(path) if path is not None else None

    def _use(self, name: str, layer: str) -> None:
        layers = self.used.setdefault(name, [])
        if layer not in layers:
            layers.append(layer)

    def section(self, name: str) -> str:
        """The section's text: the board file, else the global file, else the default."""
        if name not in SECTIONS:
            raise PromptError(f"No prompt section {name!r}")
        for layer in reversed(LAYERS):
            text = self._read(name, layer)
            if text is not None:
                self._use(name, layer)
                return _clean(text)
        return default_text(name)

    def extra_text(self, prompt: str) -> str:
        """The stacked extra directions of a prompt, not wrapped: the global text, then the board text."""
        if prompt not in EXTRAS:
            raise PromptError(f"No prompt {prompt!r} takes extra directions")
        name = f"{prompt}/extra"
        parts = []
        for layer in LAYERS:
            text = _clean(self._read(name, layer) or "")
            if text:
                self._use(name, layer)
                parts.append(text)
        return "\n\n".join(parts)

    def extra(self, prompt: str) -> str:
        """The extra directions of a prompt, ready to insert, or "" when there are none.

        A one-line prompt gets them as one line after a prefix; any other prompt under a heading."""
        text = self.extra_text(prompt)
        if not text:
            return ""
        if prompt in ONE_LINE:
            return EXTRA_PREFIX + " ".join(text.split())
        return f"{EXTRA_HEADING}\n\n{text}"

    def log_line(self) -> str | None:
        """The card log line that names each override that a prompt used, or None for defaults only."""
        if not self.used:
            return None
        return "Prompt overrides: " + ", ".join(f"{name} ({', '.join(layers)})" for name, layers in self.used.items())


def parse_name(name: str) -> str:
    """An override name as the user gives it, with or without `.md`. An unknown name raises."""
    found = name.removesuffix(".md")
    if found not in names():
        raise PromptError(f"No prompt {name!r}. Run `herdboard prompts list` for the names")
    return found


def kind(name: str) -> str:
    return "section" if name in SECTIONS else "extra"


def layers(prompts: Prompts, name: str) -> list[str]:
    """The layers whose file a prompt takes: for a section the one that wins, for extra directions each one
    that has a file. Empty: the default."""
    present = [layer for layer in LAYERS if (path := prompts.path(name, layer)) is not None and path.is_file()]
    if kind(name) == "section":
        return present[-1:]
    return [layer for layer in present if _adds_text(prompts.path(name, layer))]


def _adds_text(path: Path) -> bool:
    """Whether an extra file adds text to its prompt. An empty one does not. One that cannot be read counts:
    the prompt stops on it, and `herdboard doctor` reports it."""
    try:
        return bool(_clean(read_override(path) or ""))
    except PromptError:
        return True


def listing(prompts: Prompts) -> list[dict]:
    """Every override name, its kind and the layers that apply."""
    return [{"name": name, "kind": kind(name), "layers": layers(prompts, name)} for name in names()]


def effective_text(prompts: Prompts, name: str) -> str:
    """The text that a prompt takes: a section's text, or the stacked extra directions, not wrapped."""
    if kind(name) == "section":
        return prompts.section(name)
    return prompts.extra_text(name.removesuffix("/extra"))


def create(prompts: Prompts, name: str, layer: str) -> tuple[Path, bool]:
    """The override file of `name` in `layer`, created when it is missing: a section starts as a copy of its
    default, extra directions start empty. Returns the path, and True when it was created."""
    path = prompts.path(name, layer)
    if path is None:
        raise PromptError(f"No {layer} prompt folder", "usage")
    if path.exists():
        return path, False
    text = default_text(name) + "\n" if kind(name) == "section" else ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return path, False
    except OSError as error:
        raise PromptError(f"{path}: cannot create the prompt file: {error}", "io") from error
    return path, True


def board_folder(store, *, card=None, repository=None, board=None) -> Path | None:
    """The board folder whose overrides apply: a named board, a local card's own board, else the board of
    the repository. None when no board applies."""
    if board is not None:
        return store.resolve_board(board)
    if card is not None and card.path is not None:
        return Path(card.path)
    if repository is not None:
        return store.board_for_repo(repository)
    return None


def prompts_for(store, config_file: Path | None = None, *, card=None, repository=None, board=None) -> Prompts:
    """The prompts of a card, a repository or a named board. `repository` is a `RepoIdentity`, and serves a
    Linear card or a pull request. Without a board, only the global layer applies."""
    found = board_folder(store, card=card, repository=repository, board=board)
    return Prompts(global_dir(config_file), board_dir(found) if found is not None else None)


def for_card(store, config_file: Path | None, card, checkout: str | Path | None = None) -> Prompts:
    """The prompts of a card. A Linear card (or a card that was not read) has no board folder: the board of
    its repository applies, found from the main checkout (`checkout`). No file of the checkout is read."""
    repository = None
    if (card is None or card.path is None) and checkout:
        repository = repo_identity(Path(checkout))
    return prompts_for(store, config_file, card=card, repository=repository)


def log_use(store, ref: str, prompts: Prompts) -> None:
    """Add one line to the log of card (or automation) `ref` that names the overrides a prompt used.
    Nothing for defaults only. Best effort: a log that cannot be written does not stop the work."""
    line = prompts.log_line()
    if line is None or store is None:
        return
    try:
        activity.append(store, ref, line, "herdboard")
    except HerdboardError as error:
        print(f"herdboard: cannot log the prompt overrides: {error}", file=sys.stderr)
