import json

from support.herdboard_merge import GitHerdr

FINDINGS = {
    "version": 1,
    "problems": [
        {"severity": "high", "path": "a.py", "line": 1, "problem": "A bug.", "fix": "Fix it."},
        {"severity": "low", "path": "a.py", "line": 2, "problem": "Style.", "fix": "Rename it."},
    ],
    "questions": [],
    "limits": [],
}


def findings_text(problems=None, questions=(), limits=()) -> str:
    """A findings.json text, by default with the two problems of FINDINGS."""
    value = dict(FINDINGS, questions=list(questions), limits=list(limits))
    if problems is not None:
        value["problems"] = list(problems)
    return json.dumps(value)


NO_FINDINGS = findings_text(problems=[])


class ReviewerHerdr(GitHerdr):
    """GitHerdr with pane splits, a reviewer agent whose status follows a script, and notifications."""

    def __init__(self, root):
        super().__init__(root)
        self.reviewer_states = ["working", "idle"]
        self.findings = findings_text()
        # The findings that the reviewer writes after a repair prompt; None keeps `findings`.
        self.repaired = None
        self.review_folder = None
        self.reviewer_pane = None
        # The file that the agent in the split writes when it turns idle.
        self.output = "findings.json"

    def __call__(self, argv, timeout=120):
        args = argv[1:]
        operation = " ".join(args[:2])
        if operation == "pane split":
            self.calls.append(args)
            workspace = args[2].split(":")[0]
            pane = f"{workspace}:p{self.next_pane}"
            self.next_pane += 1
            self.panes.setdefault(workspace, [workspace + ":p1"]).append(pane)
            self.reviewer_pane = pane
            return self.reply(argv, {"pane": {"pane_id": pane}})
        if operation == "pane close":
            self.calls.append(args)
            # Herdr forgets a pane's tokens when it closes.
            self.cost_agents = [a for a in self.cost_agents if a["pane_id"] != args[2]]
            for panes in self.panes.values():
                if args[2] in panes:
                    panes.remove(args[2])
            return self.reply(argv, {"type": "ok"})
        if operation == "agent prompt" and args[2] == self.reviewer_pane:
            self.calls.append(args)
            if self.repaired is not None:
                self.findings = self.repaired
            return self.reply(argv, {"type": "ok"})
        if operation in ("notification show", "agent wait"):
            self.calls.append(args)
            return self.reply(argv, {"type": "ok"})
        if operation == "agent start" and args[2].endswith("-review"):
            self.calls.append(args)
            return self.reply(argv, {"type": "ok"})
        if operation == "agent get" and (args[2] == self.reviewer_pane or args[2].endswith("-review")):
            self.calls.append(args)
            state = self.reviewer_states.pop(0) if self.reviewer_states else "idle"
            if state is None:
                return self.reply(argv, error="agent_not_found")
            if state == "idle" and self.findings is not None and self.review_folder:
                (self.review_folder / self.output).write_text(self.findings)
            return self.reply(argv, {"agent": {"agent_status": state, "pane_id": args[2]}})
        return super().__call__(argv, timeout)
