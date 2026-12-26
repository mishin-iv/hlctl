"""The parts of the GitHub API the agent uses."""

import shutil
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from hlctl.errors import HlctlError

State = Literal["pending", "success", "failure"]
COMMENT_LIMIT = 60_000


@dataclass(frozen=True)
class PullRequest:
    number: int
    head: str
    # GitHub's trial merge into main. None while GitHub is still working it out.
    merge: str | None
    conflict: bool


class GitHub:
    def __init__(self, repo: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self.repo = repo
        self._http = httpx.Client(
            base_url=f"https://api.github.com/repos/{repo}",
            headers={
                "authorization": f"Bearer {token}",
                "accept": "application/vnd.github+json",
                "x-github-api-version": "2022-11-28",
            },
            timeout=30,
            transport=transport,
        )

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise HlctlError(f"GitHub is unreachable: {type(exc).__name__}") from exc
        if not response.is_success:
            raise HlctlError(f"GitHub answered {response.status_code} to {method} {path}")
        return response.json()

    def main(self) -> str:
        return self._call("GET", "/commits/main")["sha"]

    def pulls(self) -> list[tuple[int, str]]:
        """Number and head commit of the open pull requests. Those from forks are left out."""
        found = self._call("GET", "/pulls", params={"state": "open", "base": "main"})
        own = self.repo.lower()
        return [
            (pull["number"], pull["head"]["sha"])
            for pull in found
            if pull["head"]["repo"] and pull["head"]["repo"]["full_name"].lower() == own
        ]

    def pull(self, number: int) -> PullRequest:
        found = self._call("GET", f"/pulls/{number}")
        mergeable = found["mergeable"]
        return PullRequest(
            number,
            found["head"]["sha"],
            found["merge_commit_sha"] if mergeable else None,
            mergeable is False,
        )

    def pulls_of(self, commit: str) -> list[int]:
        """The merged pull requests that brought a commit to main."""
        found = self._call("GET", f"/commits/{commit}/pulls")
        return [pull["number"] for pull in found if pull["merged_at"]]

    def status(self, commit: str, context: str, state: State, text: str) -> None:
        body = {"state": state, "context": context, "description": text[:140]}
        self._call("POST", f"/statuses/{commit}", json=body)

    def comment(self, number: int, key: str, body: str) -> None:
        """Write a comment, or replace the one that has the same key."""
        marker = f"<!-- hlctl:{key} -->"
        if len(body) > COMMENT_LIMIT:
            body = body[:COMMENT_LIMIT] + "\n````\nThe rest is too long for a comment."
        text = {"body": f"{marker}\n{body}"}
        page = 1
        while True:
            params = {"per_page": 100, "page": page}
            found = self._call("GET", f"/issues/{number}/comments", params=params)
            for comment in found:
                if (comment["body"] or "").startswith(marker):
                    self._call("PATCH", f"/issues/comments/{comment['id']}", json=text)
                    return
            if len(found) < 100:
                break
            page += 1
        self._call("POST", f"/issues/{number}/comments", json=text)

    def checkout(self, commit: str, target: Path) -> None:
        """Download the files of a commit."""
        download(self._http, f"/tarball/{commit}", target)


def download(http: httpx.Client, url: str, target: Path) -> None:
    """Unpack a GitHub archive into `target`, without its top folder."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        archive, unpacked = Path(folder) / "archive", Path(folder) / "files"
        try:
            with http.stream("GET", url, follow_redirects=True) as response:
                if not response.is_success:
                    raise HlctlError(f"GitHub answered {response.status_code} to GET {url}")
                with archive.open("wb") as out:
                    for chunk in response.iter_bytes():
                        out.write(chunk)
        except httpx.HTTPError as exc:
            raise HlctlError(f"GitHub is unreachable: {type(exc).__name__}") from exc
        unpacked.mkdir()
        try:
            with tarfile.open(archive) as files:
                files.extractall(unpacked, filter="data")
        except tarfile.TarError as exc:
            raise HlctlError(f"{url}: bad archive: {exc}") from exc
        tops = [path for path in unpacked.iterdir() if path.is_dir()]
        if len(tops) != 1:
            raise HlctlError(f"{url}: not a GitHub archive")
        shutil.rmtree(target, ignore_errors=True)
        tops[0].rename(target)
