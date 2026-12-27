"""Which assignments may use the private worker during a Claude quota pause."""

import re


def daily_limit(value):
    """A positive explicit cap opts in. Empty, invalid and zero stay off."""
    return int(value) if re.fullmatch(r"[1-9]|1[0-2]", value) else 0


def available(limit, today, key):
    """Stop after an unavailable fallback, or one attempt per step per day."""
    # A run that found its step stale started no model and spent nothing.
    used = [row for row in today if row.get("provider") == "codex" and
            row.get("outcome") != "fallback-stale"]
    return len(used) < limit and not any(
        row.get("outcome") == "fallback-unavailable" or row.get("key") == key
        for row in used)


def eligible(step, head, branch, main):
    """Only handle steps whose exact destination can be checked again, and
    no design or phase of one (designs.py): Codex is not told of the design
    and cannot change it."""
    import designs
    action, pr = step.get("action"), step.get("pr")
    if step.get("dispatch") or step.get("merge") or step.get("ci_errors"):
        return False
    if step.get("phase") or (branch or "").startswith(designs.BRANCHES):
        return False
    if step.get("flags"):       # Codex's context leaves the scorecard out.
        return False
    if pr is None:
        if action == "fix-ci":
            failure = step.get("failure", {})
            return (failure.get("target") == "main" and failure.get("head") == main
                    and failure.get("fix_branch") == "auto/fix-ci-" + main[:7])
        if action == "fix-flake":
            source = step.get("flake", {}).get("head", "")
            return (bool(re.fullmatch("[0-9a-f]{40}", source)) and
                    step.get("fix_branch") == "auto/fix-flake-" + source[:7])
        # Each upgrade needs a file outside the fallback publisher's allowlist.
        # Wait for Claude before spending an attempt on an unpublishable patch.
        return action == "implement" and not step.get("main_ci")
    target = step.get("failure", {}) if action == "fix-ci" else step
    if (not head or target.get("head") != head or not branch or
            target.get("branch") != branch or branch in ("main", "auto-research-state")
            or step.get("base", "main") != "main" or step.get("judge_changed")):
        return False
    if action in ("review", "final-check"):
        return (not step.get("draft") and step.get("open_threads") == 0 and
                step.get("approvable") is True and step.get("base") == "main" and
                step.get("ci", {}).get("state") == "success" and
                step.get("benchmark", {}).get("status") in ("pass", "not-needed"))
    if action == "ready":
        return bool(step.get("draft") and step.get("mark_ready"))
    if action == "close":
        verdict = step.get("benchmark", {})
        return (verdict.get("status") == "no-gain" and
                verdict.get("platforms") != "linux" and bool(verdict.get("targets")))
    if action == "fix-ci":
        return (target.get("pr") == pr and
                target.get("target") in ("auto", "opted-in"))
    return action == "fix" and step.get("base") == "main"
