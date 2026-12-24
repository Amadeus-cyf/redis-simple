"""How a review agent's review body lists its own points and checks those of
an earlier review (.claude/agents/auto-review.md). This is the one
definition: review_loop.py reads bodies with it, and next_step.py imports
it rather than keeping a copy. review_loop_test.py fails when next_step.py
defines one of these patterns under the name a copy had (#151's) and it
differs from the pattern here.

A body lists a point under a severity heading (`**Nits**`, `### must-fix`)
over a list, or as a list item that starts with its severity
(`- **nit** ...`). Either may say more after the severity, after `,` `;`
`—` `–` or ` - ` (`**Nits, left for the owner**`, `- **Nit, in the body:**
...`). A later review checks the points an earlier round's body alone
listed in a list under a heading naming that round (`**Round 1,
checked**`) or the final check (`**Final check, checked**`), each item
naming a point as that review numbered it (`- Nit 2: verified in
abc1234`) or by its label in the table (`- **Final.1**: verified`,
`- 2.1: accepted`). An item that gives no status takes its heading's
(`**Round 1, verified**`). A negated word (`not verified`) is still open,
never the word it negates.
"""

import re

SEVERITIES = ("must-fix", "should-fix", "nit")
# What a check says, checked_status()'s words in review_loop.py.
CHECKS = ("verified", "accepted", "left for the owner", "still open")

QUALIFIER = r"(?:\s*[,;—–]|\s+-\s)[^*]*?"
HEADING = re.compile(r"^(?:#{1,6}\s+(?:\*\*)?|\*\*)"
                     r"(must-fix|should-fix|nits?)(?:" + QUALIFIER + r")?"
                     r"(?::\*\*|\*\*:?|:)?(?:\s*\([^)]*\))?\s*:?\s*$",
                     re.IGNORECASE)
ITEM = re.compile(r"^ ?(?:[-*+]|\d+[.)])\s+")
TAGGED_ITEM = re.compile(r"^ ?(?:[-*+]|\d+[.)])\s+\*\*(must-fix|should-fix"
                         r"|nits?)(?:" + QUALIFIER + r")?:?\*\*(.*)",
                         re.IGNORECASE)
CHECKED_HEADING = re.compile(r"^(?:#{1,6}\s+(?:\*\*)?|\*\*)"
                             r"(?:round (\d+)|final check)\b"
                             r"([^*]*)(?:\*\*.*)?$", re.IGNORECASE)
ANY_HEADING = re.compile(r"^(?:#{1,6}\s|\*\*[^*]+\*\*:?$)")
CHECK_ITEM = re.compile(r"^ ?(?:[-*+]|\d+[.)])\s+(?:\*\*)?"
                        r"(?:(must-fix|should-fix|nits?)\s*#?\s*(\d+)"
                        r"|(final|\d+)\.(\d+))\b(.*)", re.IGNORECASE)
CHECK_WORDS = (r"(verified|accepted|left for the owner|still open"
               r"|still wrong|not fixed|not (?:yet )?(?:verified|accepted)"
               r"|unverified)")
ITEM_STATUS = re.compile(r"^[\s*:·—–-]*(?:\([^)]*\)[\s*:·—–-]*)?" +
                         CHECK_WORDS, re.IGNORECASE)
HEADING_STATUS = re.compile(r"\b" + CHECK_WORDS + r"\b", re.IGNORECASE)


def severity_name(word):
    word = word.lower()
    return "nit" if word.startswith("nit") else word


def check_word(word):
    """One of CHECKS for a word CHECK_WORDS matched."""
    word = word.lower()
    if word in CHECKS:
        return word
    return "still open"


def listed(body):
    """The points a review's body lists, in order: [severity, text]. A text
    holds the item's line and the lines that continue it."""
    points = []
    section = None
    point = None  # the one that an indented line continues
    after_blank = True
    for line in (body or "").replace("\r", "").split("\n"):
        if not line.strip():
            after_blank = True
            continue
        if heading := HEADING.match(line.strip()):
            section, point = severity_name(heading[1]), None
        elif ITEM.match(line):
            point = None
            if tagged := TAGGED_ITEM.match(line):
                point = [severity_name(tagged[1]), tagged[2].strip()]
            elif section:
                point = [section, ITEM.sub("", line).strip()]
            if point:
                points.append(point)
        elif not line.startswith((" ", "\t")):
            if after_blank:
                section = None
            if after_blank or ANY_HEADING.match(line.strip()):
                point = None
            elif point:
                point[1] += " " + line.strip()
        elif point:
            point[1] += " " + line.strip()
        after_blank = False
    return points


def body_points(body):
    """How many points of each severity a review's body lists."""
    counts = dict.fromkeys(SEVERITIES, 0)
    for severity, _ in listed(body):
        counts[severity] += 1
    return counts


def body_checks(body):
    """{(review, severity, number): status} for the points of earlier
    reviews a review's body checks, each status one of CHECKS. `review` is
    a round's number or "final"; `severity` is None for an item that names
    the point by its label (`final.1`), `number` then the point's place in
    that review's points."""
    found = {}
    section = None  # (the round or "final", its heading's status or None)
    after_blank = True
    for line in (body or "").replace("\r", "").split("\n"):
        if not line.strip():
            after_blank = True
            continue
        if heading := CHECKED_HEADING.match(line.strip()):
            word = HEADING_STATUS.search(heading[2])
            section = (int(heading[1]) if heading[1] else "final",
                       check_word(word[1]) if word else None)
        elif ANY_HEADING.match(line.strip()):
            section = None
        elif section and (item := CHECK_ITEM.match(line)):
            word = ITEM_STATUS.match(item[5])
            status = check_word(word[1]) if word else section[1]
            if status and item[1]:
                found.setdefault((section[0], severity_name(item[1]),
                                  int(item[2])), status)
            elif status:
                review = ("final" if item[3].lower() == "final" else
                          int(item[3]))
                found.setdefault((review, None, int(item[4])), status)
        elif (after_blank and not ITEM.match(line) and
              not line.startswith((" ", "\t"))):
            section = None
        after_blank = False
    return found
