"""Reads GitHub's REST API through `gh api`, for the automation's scripts.

GraphQL is blocked in the cloud sandbox the automation runs in, so `gh pr`
and similar commands fail there; `gh api` with REST paths works. Tests
replace Rest with a class that serves recorded responses.

One failed request would cost the routine its whole run, so a failure that
may pass (GitHub's 5xx and 429 answers, a network error, a `gh` that hangs)
is tried again; a refusal (4xx) is not.
"""

import json
import re
import subprocess
import time

PAGE_SIZE = 100
ATTEMPTS = 3
RETRY_SECONDS = 2
TIMEOUT_SECONDS = 120
_MAY_PASS = re.compile(
    r"HTTP (429|5\d\d)|time(d )?out|connection (reset|refused)|"
    r"unexpected EOF|TLS handshake|temporary failure", re.IGNORECASE)


class RestError(Exception):
    pass


class RateLimitError(RestError):
    """GitHub refuses the token's requests until its limit resets."""


class Rest:
    """GET requests to api.github.com, authenticated by `gh`. `requests`
    counts them, each page and each retry included."""

    def __init__(self, sleep=time.sleep):
        self._sleep = sleep
        self.requests = 0

    def _run_once(self, path):
        self.requests += 1
        try:
            result = subprocess.run(
                ["gh", "api", "-H", "Accept: application/vnd.github+json",
                 path], capture_output=True, check=False,
                timeout=TIMEOUT_SECONDS)
        except FileNotFoundError as error:
            raise RestError("gh is not installed") from error
        except subprocess.TimeoutExpired as error:
            raise RestError(f"gh api {path}: no answer in "
                            f"{TIMEOUT_SECONDS} seconds (timeout)") from error
        if result.returncode != 0:
            lines = result.stderr.decode(errors="replace").strip().splitlines()
            message = lines[-1] if lines else "failed"
            refused = "rate limit" in message.lower()
            raise (RateLimitError if refused else RestError)(
                f"gh api {path}: {message}")
        return result.stdout

    def _run(self, path):
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return self._run_once(path)
            except RestError as error:
                if attempt == ATTEMPTS or not _MAY_PASS.search(str(error)):
                    raise
                self._sleep(RETRY_SECONDS * attempt)
        raise AssertionError("not reached")

    def get(self, path):
        """One response, decoded from JSON."""
        return json.loads(self._run(path))

    def get_all(self, path, key=None):
        """Every page of a list, or of the list under `key` in an object."""
        separator = "&" if "?" in path else "?"
        items = []
        page = 1
        while True:
            data = self.get(f"{path}{separator}per_page={PAGE_SIZE}"
                            f"&page={page}")
            batch = data[key] if key else data
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                return items
            page += 1

    def download(self, path):
        """Raw bytes, such as an artifact's zip archive."""
        return self._run(path)
