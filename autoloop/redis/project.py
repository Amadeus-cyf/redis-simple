"""What the engine has to know of this project: the only module of this
folder that it imports. For another project, write this folder anew.

These are the facts that decide or limit something, so the improve agent may
not change them (improve_step.FORBIDDEN). The words its agents are told, which
it may change, are in briefs.py, and those of the evaluations in
eval_briefs.py."""

import re

import briefs            # noqa: F401  (the engine takes all of these here)
import eval_briefs       # noqa: F401
import eval_build        # noqa: F401
import eval_commands     # noqa: F401
import eval_idea         # noqa: F401

REPOSITORY = "Amadeus-cyf/erukv"
# The owner's line under every commit an agent makes.
OWNER_TRAILER = ("Co-Authored-By: 久遠寺有珠 "
                 "<43771138+Amadeus-cyf@users.noreply.github.com>")
# The scripts here that the agents or the coordinator run.
UPSTREAM = "check_upstream.py"
TOOLS = ("eval_idea.py", "hot_functions.py", "redis_gaps.py")

# The files benchmark.yml's setup job treats as editing the judge.
JUDGE_PATHS = re.compile(r"^(scripts/measure/|scripts/build_latest_redis\.sh$"
                         r"|\.github/workflows/benchmark\.yml$)")
# What says which checks CI runs on a pull request and what passes them. A
# phase of a design that changes one waits for the owner's merge
# (merge_phase.py). CI_CASES are left out: a new command adds its cases to the
# comparisons, and the reviewer judges those as it judges the tests and their
# list in CMakeLists.txt.
CI_GATE = (".github/", "scripts/", ".clang-format", ".clang-tidy",
           "CMakePresets.json")
CI_CASES = ("scripts/compare_with_redis.py",
            "scripts/compare_side_effects.py", "scripts/README.md")
# What the compilers build.
BUILT_CODE = re.compile(r"(\.(c|cc|cpp|h|hpp)$|(^|/)CMakeLists\.txt$"
                        r"|^CMakePresets\.json$|^cmake/|^third_party/)")

# CI's job that runs compare_with_redis.py, compare_side_effects.py, and the
# AOF and RDB interoperability checks against the latest Redis.
COMPATIBILITY_CHECK = "Redis Compatibility / Ubuntu"
# CI's steps whose outcome a rerun of the same commit does not change. A test
# step is left out: a test can fail now and then. So is "Build Redis", which
# downloads Redis.
DETERMINISTIC_STEPS = frozenset({
    "Check clang-format", "Configure compile commands", "Run clang-tidy",
    "Test the benchmark judge", "Test the automation's scripts",
    "Configure debug build", "Build debug target", "Build debug targets",
    "Configure release build", "Build release targets",
    "Configure sanitizer build", "Build sanitizer targets",
    "Configure ThreadSanitizer build", "Build ThreadSanitizer targets",
    "Build server", "Configure fuzz build", "Build fuzz targets",
    "Build base and head",
})
# The private repository's token for the hidden check's status, by its name
# in the environment.
STATUS_TOKEN = "ERUKV_STATUS_TOKEN"
# What the hidden check's workflows run beside its tasks from outside
# autoloop/ (eval_hidden.BESIDE).
BESIDE_TASKS = ("scripts/build_latest_redis.sh",)

# The sections of a large feature's design, in this order.
DESIGN_SECTIONS = ("Goal", "Left out", "How Redis does it",
                   "How this server does it", "Performance", "Risks",
                   "Phases")


def adds_feature(file):
    """Whether a pull request's changed file shows a new feature: a command
    added to the command table."""
    return (file.get("filename") == "server/commands/command.cpp" and
            bool(re.search(r'^\+\s*\w+Command\(\s*"[A-Z]',
                           file.get("patch") or "", re.MULTILINE)))
