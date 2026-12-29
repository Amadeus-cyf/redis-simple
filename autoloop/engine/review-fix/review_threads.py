"""Constrain replies to blocking reviewer threads on the planned PR."""

import json
import re

import review_body
import review_loop
import review_step

ANSWER = {
    "type": "array",
    "items": {"type": "object", "additionalProperties": False,
              "required": ["id", "status", "evidence"],
              "properties": {"id": {"type": "integer"}, "evidence": {"type": "string"},
                             "status": {"type": "string",
                                        "enum": ["verified", "accepted", "open"]}}},
}



def quiet(text):
    """Text with each @login in backticks, so the publisher's account
    mentions no one: a model echoing an untrusted pull request could
    otherwise make it notify any GitHub user."""
    return re.sub(r"(?<![\w`@])@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)\b",
                  r"`@\1`", text)

def outstanding(reviews, comments):
    """Use the table's numbering. Inline points have their own reply path."""
    pending = {}
    for row in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        if not review_step.by_review_agent(row):
            continue
        body = row["body"]
        tag = review_loop.parse_tag(body)
        if not tag:
            continue
        for (round_, severity, index), status in review_body.body_checks(body).items():
            if status not in ("verified", "accepted"):
                continue
            for label, key in list(pending.items()):
                if ((severity and key == (round_, severity, index)) or
                        (not severity and label == f"{round_}.{index}")):
                    del pending[label]
        if tag["kind"] == "lgtm":
            continue
        round_ = tag.get("round", "final")
        inline = []
        for item in comments:
            if (item.get("pull_request_review_id") == row["id"] and
                    not item.get("in_reply_to_id") and review_step.by_review_agent(item)):
                if point := review_step._POINT.match(review_step.first_line(item["body"])):
                    inline.append(review_body.severity_name(point[1]))
        points = review_step.review_points(body, inline)
        for idx in range(len(inline), len(points)):
            severity = points[idx]
            if severity != "nit":
                pending[f"{round_}.{idx + 1}"] = (
                    round_, severity, points[:idx + 1].count(severity))
    return sorted(pending)


def require_checks(body, expected):
    """A clean review must account for prior blocking points with evidence."""
    checks = review_body.body_checks(body)
    for (_, severity, _), status in checks.items():
        if severity == "must-fix" and status == "left for the owner":
            raise ValueError("a must-fix remains")
    for label in expected:
        round_, index = label.split(".")
        key = ("final" if round_ == "final" else int(round_), None, int(index))
        entries = [m for line in body.splitlines() if (m := review_body.CHECK_ITEM.match(line))
                   and m[3] and f"{m[3].lower()}.{m[4]}" == label]
        if len(entries) != 1 or checks.get(key) not in ("verified", "accepted"):
            raise ValueError("missing or duplicated body-point verification")
        match = review_body.ITEM_STATUS.match(entries[0][5])
        if not match or not entries[0][5][match.end():].strip(" :.-"):
            raise ValueError("missing verification evidence")


def checked(context, result):
    """Require a decision on every open point. No model-selected destination."""
    if not isinstance(result, dict):
        raise ValueError("missing review")
    result = result.copy()
    answers = result.pop("threads", [])
    if not isinstance(answers, list):
        raise ValueError("invalid thread answers")
    data = json.loads(context)
    roots = {row["id"]: row["node_id"] for row in data["pulls/{}/comments"]
             if row["id"] in data["blocking_threads"]}
    if len(roots) != data["step"]["open_threads"] or len(answers) != len(roots):
        raise ValueError("missing or stale thread checks")
    replies = {}
    for item in answers:
        if (not isinstance(item, dict) or set(item) != {"id", "status", "evidence"} or
                type(item["id"]) is not int or item["id"] not in roots or
                not isinstance(item["evidence"], str)):
            raise ValueError("unexpected thread")
        root = item["id"]
        node = roots.pop(root)
        reason = quiet(" ".join(item["evidence"].split()))
        if (not node or not reason or len(reason) > 1200 or
                any(tag in reason for tag in ("<!--", "🔍", "🧭", "**Conclusion:", "\0"))):
            raise ValueError("invalid verification evidence")
        # `owner` (review_publish.verdicts): the point is left for them.
        if (item["status"] == "open" and
                result.get("verdict") in ("changes", "owner")):
            continue
        if item["status"] == "verified":
            status = "verified in " + data["step"]["head"][:7]
        elif item["status"] == "accepted":
            status = "accepted"
        else:
            raise ValueError("unresolved point blocks a clean verdict")
        replies[node] = (root, f"🔍 **Review agent** · {status}: {reason}")
    return result, replies


THREADS = """query($owner: String!, $repo: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      headRefOid isDraft state baseRefOid
      reviewThreads(first: 100, after: $cursor) {
        nodes { id isResolved comments(first: 1) { nodes { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""
RESOLVE = """mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
}"""


def publish(writer, repository, plan, replies):
    """Resolve only exact roots mapped by GitHub. Never publish a model URL."""
    if not replies:
        return
    owner, repo = repository.split("/")
    variables = dict(owner=owner, repo=repo, pr=plan["pr"], cursor=None)
    matches = {}
    while True:
        response = writer.send("POST", "graphql", dict(query=THREADS, variables=variables))
        if response.get("errors"):
            raise ValueError("cannot verify threads")
        pr = response["data"]["repository"]["pullRequest"]
        if (pr["headRefOid"] != plan["head"] or pr["baseRefOid"] != plan["main"]
                or pr["isDraft"] or pr["state"] != "OPEN"):
            raise ValueError("PR moved during thread check")
        page = pr["reviewThreads"]
        for thread in page["nodes"]:
            comments = thread["comments"]["nodes"]
            if comments and comments[0]["id"] in replies:
                matches[comments[0]["id"]] = thread
        info = page["pageInfo"]
        if not info["hasNextPage"] or matches.keys() == replies.keys():
            break
        variables["cursor"] = info["endCursor"]
    if matches.keys() != replies.keys():
        raise ValueError("thread no longer present")
    for node, (root, body) in replies.items():
        thread = matches[node]
        path = f"repos/{repository}/pulls/{plan['pr']}/comments/{root}/replies"
        posted = writer.send("POST", path, {"body": body})
        if not review_step.by_review_agent(posted) or posted["in_reply_to_id"] != root:
            raise ValueError("could not verify thread reply")
        if not thread["isResolved"]:
            reply = writer.send("POST", "graphql", dict(query=RESOLVE, variables={"id": thread["id"]}))
            if (reply.get("errors") or reply["data"]["resolveReviewThread"]["thread"]
                    != {"id": thread["id"], "isResolved": True}):
                raise ValueError("thread could not be resolved")
