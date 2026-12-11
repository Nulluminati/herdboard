"""Fixed inputs for every agent prompt that `herdboard.prompts` can change, and the texts they give.

Each case builds one prompt with the defaults, or with the `Prompts` that a test passes. The expected
default texts are in `tests/fixtures/prompts/<case>.txt`: they pin the prompts byte for byte.
"""

from pathlib import Path

from herdboard import agent_review, automation_plan, brief, factory, merge, mockup, plan, pr_reviews, pr_write
from herdboard.automations import Automation
from herdboard.pr_reviews import PullRequest
from support.herdboard_brief import todo
from support.paths import ROOT

FIXTURES = ROOT / "tests" / "fixtures" / "prompts"

CARD = todo(
    ref="k2m4",
    board="acme-shop",
    path=Path("/todos/boards/acme-shop"),
    title="Add a coupon field to checkout",
    due=None,
    tags=["checkout"],
    body=["Customers ask for coupons.", "", "- Validate the code on the server"],
    type="feature",
)
LOG = [
    {"time": "2026-12-01 10:00", "author": "herdboard", "message": "Planning started: claude."},
    {"time": "2026-12-01 10:30", "author": "claude", "message": "Chose server checks.\nThe client only shows."},
]
PLAN_TEXT = "# Plan: Add a coupon field\n\n## Goal\nCoupons at checkout.\n"
CARD_FILES = [
    {"name": "plan.md", "path": "/todos/boards/acme-shop/cards/k2m4/attachments/plan.md", "size": 120},
    {"name": "mockup-form.png", "path": "/todos/boards/acme-shop/cards/k2m4/attachments/mockup-form.png", "size": 9},
]
RECORD = {
    "ref": "k2m4",
    "worktree_path": "/work/acme-shop/k2m4-coupon",
    "branch": "k2m4-coupon",
    "base": "main",
}
TEMPLATE = Path("/work/x/.github/pull_request_template.md")
REVIEW = Path("/state/reviews/k2m4-1")
FACTORY_RUN = Path("/state/factory/k2m4-run")
EVIDENCE = {"folder": FACTORY_RUN / "evidence", "run": "k2m4-run", "contract_digest": "abc123"}
AUTOMATION = Automation(
    id="a7",
    title="Update dependencies",
    schedule="weekly mon 09:00",
    board="acme-shop",
    body="Bump the lock file.",
    may_merge_prs=True,
    factory=True,
)
PULL_REQUEST = PullRequest(
    number=42,
    title="Fix rounding in totals",
    url="https://github.com/acme/shop/pull/42",
    author="someone",
    draft=False,
    head_sha="0123abcd",
    head_branch="fix-rounding",
    requested=True,
    mine=False,
)
PR_RECORD = {
    "repo": "acme/shop",
    "number": 42,
    "hunk_session": "hunk-7",
    "worktree_path": "/work/pr/acme-shop-42",
    "agent": "claude",
}


def _with(prompts) -> dict:
    """The `prompts` argument, left out for the defaults."""
    return {} if prompts is None else {"prompts": prompts}


def _plan(prompts, **changes):
    arguments = dict(
        worktree=Path("/work/acme-shop/k2m4-coupon"),
        branch="k2m4-coupon",
        base="main",
        status=" M src/cart.py\n",
        work_agent=True,
        plan=PLAN_TEXT,
        files=CARD_FILES,
        log=LOG,
        plan_file=Path("/todos/boards/acme-shop/cards/k2m4/attachments/plan.md"),
        command="herdboard",
    )
    arguments.update(changes)
    return plan.brief_text(CARD, **arguments, **_with(prompts))


def _automation_plan(prompts, **changes):
    arguments = dict(
        worktree=Path("/work/acme-shop/a7-plan"),
        branch="auto/a7-plan",
        base="main",
        repoless=False,
        plan=PLAN_TEXT,
        files=[],
        log=LOG,
        plan_file=Path("/todos/automations/a7/attachments/plan.md"),
        command="herdboard",
    )
    arguments.update(changes)
    item = AUTOMATION if not arguments["repoless"] else Automation(id="a8", title="Sort the inbox", schedule="daily")
    return automation_plan.brief_text(item, **arguments, **_with(prompts))


def _work(prompts, **changes):
    arguments = dict(
        repository="github.com/acme/shop",
        worktree="/work/acme-shop/k2m4-coupon",
        branch="k2m4-coupon",
        base="main",
        command="herdboard",
        log=LOG,
        plan=PLAN_TEXT,
        attachments=CARD_FILES,
        factory=True,
        evidence=EVIDENCE,
    )
    arguments.update(changes)
    return brief.brief_text(CARD, **arguments, **_with(prompts))


def _review(prompts, focus=None):
    return agent_review.request_text(
        CARD,
        RECORD,
        "main",
        REVIEW,
        ["src/coupon.py"],
        CARD_FILES,
        browser=True,
        focus=focus,
        history="## Earlier rounds\n\nRead them first.",
        **_with(prompts),
    )


def _repoless_review(prompts):
    return agent_review.repoless_request_text(
        CARD, {**RECORD, "worktree_path": "/work/k2m4"}, REVIEW, CARD_FILES, browser=True, **_with(prompts)
    )


def _lens(lens):
    def build(prompts):
        return agent_review.request_text(
            CARD,
            RECORD,
            "main",
            FACTORY_RUN / "round-1" / lens,
            ["src/coupon.py"],
            CARD_FILES,
            browser=True,
            focus=factory.LENS_FOCUS[lens],
            history="",
            **_with(prompts),
        )

    return build


def _approver(prompts):
    return factory.policy_request(CARD, RECORD, FACTORY_RUN, FACTORY_RUN / "approver", 2, **_with(prompts))


def _round(prompts, evidence=None):
    return factory.builder_message("k2m4", FACTORY_RUN / "round-1", "herdboard", evidence, **_with(prompts))


def _feedback(prompts):
    return merge.PR_FEEDBACK_PROMPT.format(
        ref="k2m4",
        url="https://github.com/acme/shop/pull/7",
        summary="2 new comments",
        owner="acme",
        repo="shop",
        number="7",
        command="herdboard",
        **_with(prompts),
    )


def _description(prompts, templates=()):
    return pr_write.request_text(
        CARD,
        "k2m4",
        {"worktree": "/work/acme-shop/k2m4-coupon", "branch": "k2m4-coupon", "base": "main"},
        Path("/state/prs/k2m4-1"),
        list(templates),
        LOG,
        "herdboard",
        **_with(prompts),
    )


def _pr_review(prompts):
    return pr_reviews.prompt_text(PR_RECORD, PULL_REQUEST, "pi", **_with(prompts))


def _mockup(prompts, images=()):
    return mockup._instruction("  A checkout form with a coupon field.\n", "high", list(images), **_with(prompts))


CASES = {
    "plan": _plan,
    "plan-repoless": lambda prompts: _plan(prompts, repoless=True, status="", work_agent=False),
    "plan-new-repo": lambda prompts: _plan(prompts, new_repo_path=Path("/projects/shop"), plan=None, log=[]),
    "automation-plan": _automation_plan,
    "automation-plan-repoless": lambda prompts: _automation_plan(prompts, repoless=True, plan=None),
    "work": _work,
    "work-repoless": lambda prompts: _work(
        prompts, repoless=True, attachments_dir="/work/k2m4/attachments", factory=False, evidence=None
    ),
    "review": _review,
    "review-repoless": _repoless_review,
    **{f"lens-{lens}": _lens(lens) for lens in ("security", "ux", "ui", "code")},
    "approver": _approver,
    "factory-round": _round,
    "factory-round-evidence": lambda prompts: _round(prompts, FACTORY_RUN / "evidence"),
    "pr-feedback": _feedback,
    "pr-description": _description,
    "pr-description-template": lambda prompts: _description(prompts, [TEMPLATE]),
    "pr-review": _pr_review,
    "mockup": _mockup,
    "mockup-images": lambda prompts: _mockup(prompts, [Path("/tmp/draft.png")]),
}


def expected(case: str) -> str:
    return (FIXTURES / f"{case}.txt").read_text(encoding="utf-8")
