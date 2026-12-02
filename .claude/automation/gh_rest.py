"""Reads GitHub's REST API through `gh api`, for the automation's scripts.

GraphQL is blocked in the cloud sandbox the automation runs in, so `gh pr`
and similar commands fail there; `gh api` with REST paths works. Tests
replace Rest with a class that serves recorded responses.
"""

import json
import subprocess

PAGE_SIZE = 100


class RestError(Exception):
    pass


class Rest:
    """GET requests to api.github.com, authenticated by `gh`."""

    def _run(self, path):
        try:
            result = subprocess.run(
                ["gh", "api", "-H", "Accept: application/vnd.github+json",
                 path], capture_output=True, check=False)
        except FileNotFoundError as error:
            raise RestError("gh is not installed") from error
        if result.returncode != 0:
            message = result.stderr.decode(errors="replace").strip()
            raise RestError(f"gh api {path}: {message.splitlines()[-1:]}")
        return result.stdout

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
