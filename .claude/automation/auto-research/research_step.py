"""Choose a single new upgrade, Redis feature or optimization."""

import re


def main_ci(rest, repository):
    """The conclusion of main's latest finished ci run. A newer push cancels
    an older run, so cancelled runs say nothing about main."""
    runs = rest.get(f"repos/{repository}/actions/workflows/ci.yml/runs"
                    "?branch=main&event=push&per_page=10")["workflow_runs"]
    done = [run for run in runs if run["status"] == "completed" and
            run["conclusion"] != "cancelled"]
    if not done:
        return None
    run = max(done, key=lambda r: r["created_at"])
    return {"conclusion": run["conclusion"], "url": run.get("html_url"),
            "head": run["head_sha"]}


def mark_covered(upstream, pulls):
    """Each item behind upstream, with the open pull request that already
    moves it (any branch's: the owner's and Dependabot's count)."""
    items = []
    for item in (upstream or {}).get("behind", []):
        words = [w.lower() for w in item.get("keywords") or [item["name"]]]
        covering = [p["number"] for p in pulls
                    if any(w in (p["title"] + " " + p["head"]["ref"]).lower()
                           for w in words)]
        items.append({**item, "covered_by": covering})
    return items


def names_release(text, release):
    """Whether text names a release's version, such as 3.7.2 for v3.7.2,
    and not a longer one that holds it (13.7.2, 3.7.20)."""
    version = re.search(r"\d+(\.\d+)*", release or "")
    return bool(version) and bool(re.search(
        rf"(?<![\d.]){re.escape(version[0])}(?!\.?\d)", text))


def mark_rejected(items, closed):
    """Adds to each item the pull requests closed without merging that moved
    it to its latest release: that release was tried and given up."""
    for item in items:
        words = [w.lower() for w in item.get("keywords") or [item["name"]]]
        item["rejected_by"] = [
            p["number"] for p in closed if not p.get("merged_at") and
            any(w in (p["title"] + " " + p["head"]["ref"]).lower()
                for w in words) and
            names_release(" ".join((p["title"], p["head"]["ref"],
                                    p.get("body") or "")), item["latest"])]


def unchecked(upstream):
    """What check_upstream.py could not check, each with its error: an
    upgrade there would go unseen."""
    return [{"name": item["name"], "error": item["error"]}
            for item in (upstream or {}).get("items", [])
            if item.get("error")]


def decide(state):
    """Require a free research slot and green CI on the current main head."""
    if len(state["auto"]) >= state.get("max_auto", 1):
        return {"action": "none", "pr": None,
                "reason": "the open research pull request limit is reached"}
    ci = state.get("main_ci") or {}
    if (ci.get("conclusion") != "success" or
            not ci.get("head") or ci["head"] != state.get("main_head")):
        return {"action": "none", "pr": None,
                "reason": "waiting for green CI on main"}
    return dict(choose(state), research_base=ci["head"])


def choose(state):
    """Prefer an untried release when there is one."""
    free = [item for item in state["upstream"]
            if not item["covered_by"] and not item.get("rejected_by")]
    rejected = [item for item in state["upstream"]
                if not item["covered_by"] and item.get("rejected_by")]
    failed = state.get("unchecked") or []
    if free:
        decision = {"action": "upgrade", "pr": None,
                    "reason": f"{free[0]['name']} {free[0]['current']} "
                    f"is behind {free[0]['latest']}", "upgrade": free[0],
                    "upstream": state["upstream"]}
    else:
        decision = {"action": "implement", "pr": None,
                    "reason": ("room for a new research pull request"
                               if state.get("loop") == "research" else
                               "no auto/ pull request is open"),
                    "upstream": state["upstream"]}
    if rejected:
        decision["reason"] += "; not taken again: " + ", ".join(
            f"{item['name']} {item['latest']} (closed unmerged in "
            f"{', '.join(f'#{n}' for n in item['rejected_by'])})"
            for item in rejected)
    if failed:
        decision["unchecked"] = failed
        decision["reason"] += (
            f"; {len(failed)} upstream check"
            f"{'s' if len(failed) > 1 else ''} failed ("
            f"{', '.join(item['name'] for item in failed)}): an upgrade "
            "there would go unseen")
    return decision
