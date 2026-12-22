"""Track the review body points a clean verdict must address."""

import review_body
import review_loop
import review_step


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
