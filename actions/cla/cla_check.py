#!/usr/bin/env python3
"""Decide whether a pull request's contributors have agreed to this repository's CLA.

The agreement is a comment on the pull request. The record of it is a JSON file on a branch of
this repository. Nothing is stored anywhere else and no cross-repository token is used.

This replaces contributor-assistant/github-action, which was archived on 2026-03-23 and whose
last release declares a Node.js runtime that GitHub is withdrawing. The record it wrote is kept
byte-compatible, so either side can be rolled back to the other.

Run by actions/cla/action.yml. Everything it needs arrives in the environment.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
MARKER = "<!-- glodi-cla-check -->"


# --------------------------------------------------------------------------------------------
# Pure helpers. These are what the tests exercise most heavily; none of them touches the network.
# --------------------------------------------------------------------------------------------


def matches(login: str, pattern: str) -> bool:
    """Is `login` matched by an allowlist pattern, where only `*` is special?

    Anchored, and `[`, `]` and `.` are literal, so `*[bot]` matches `dependabot[bot]` and
    `bot*` does not. The archived action built an unanchored regex here, so its `bot*`
    matched `robot-x`.
    """
    pattern = pattern.strip()
    if not pattern:
        return False
    expression = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.fullmatch(expression, login) is not None


def allowlisted(login: str, allowlist: str) -> bool:
    return any(matches(login, pattern) for pattern in allowlist.split(","))


def said(text: str, sentence: str) -> bool:
    """Did a comment say `sentence`? Compared trimmed and case-folded, as the sentence is prose."""
    return text.strip().casefold() == sentence.strip().casefold()


def attributed_user(commit: dict) -> dict:
    """Who is answerable for a commit: its author, or its committer where the author is unlinked.

    Returns {"login", "id"} for a commit whose author email GitHub has matched to an account,
    and {"name", "email"} with no id for one it has not. The archived action gave the latter an
    id of "", which could never equal a signature's id, so a pull request containing such a
    commit could never pass and nothing said why.
    """
    for key in ("author", "committer"):
        user = commit.get(key)
        if user and user.get("login"):
            return {"login": user["login"], "id": user["id"]}
    raw = (commit.get("commit") or {}).get("author") or {}
    return {"name": raw.get("name") or "(no name)", "email": raw.get("email") or "(no email)"}


def comment_body(unsigned: list, unattributable: list, document_url: str, sentence: str) -> str:
    """The one comment this check keeps on a pull request."""
    if not unsigned and not unattributable:
        return (
            f"{MARKER}\nThe contributor licence is agreed for every commit in this pull "
            "request. Thank you.\n"
        )

    lines = [MARKER, "Thank you for this contribution. Before it can be merged, the contributor "
             "licence has to be agreed to."]

    if unsigned:
        who = ", ".join(f"@{user['login']}" for user in unsigned)
        lines += [
            "",
            f"Still to agree: {who}",
            "",
            f"Please read [the Contributor License Agreement]({document_url}) -- it is a licence "
            "grant, not a copyright assignment, so you keep the copyright in what you write -- "
            "and, if you agree to it, post a new comment on this pull request saying exactly:",
            "",
            f"> {sentence}",
            "",
            "One agreement covers your later contributions here too. Comment `recheck` to run "
            "this check again.",
        ]

    if unattributable:
        rows = "\n".join(
            f"- `{user['name']} <{user['email']}>`" for user in unattributable
        )
        lines += [
            "",
            "Some commits here are not attributed to any GitHub account, so nobody can agree to "
            "the licence on their behalf:",
            "",
            rows,
            "",
            "Add that email address to your GitHub account, or rewrite the commits to use an "
            "address that is already on it, and push again.",
        ]

    return "\n".join(lines) + "\n"


def signature(user: dict, comment: dict, repository_id: int, pull_request: int) -> dict:
    """One record in the signature file, in the field order the archived action wrote."""
    return {
        "name": user["login"],
        "id": user["id"],
        "comment_id": comment["id"],
        "created_at": comment["created_at"],
        "repoId": repository_id,
        "pullRequestNo": pull_request,
    }


# --------------------------------------------------------------------------------------------
# The API. One class, so a test can put a fake in its place.
# --------------------------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status


class Api:
    def __init__(self, token: str):
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None) -> dict | list:
        url = path if path.startswith("http") else f"{API}{path}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "glodi-cla-check")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request) as response:
                raw = response.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode(errors="replace")) from None

    def get(self, path: str):
        return self.request("GET", path)

    def paginated(self, path: str) -> list:
        items: list = []
        page = 1
        while True:
            joiner = "&" if "?" in path else "?"
            batch = self.request("GET", f"{path}{joiner}per_page=100&page={page}")
            if not batch:
                return items
            items += batch
            if len(batch) < 100:
                return items
            page += 1


# --------------------------------------------------------------------------------------------
# The check.
# --------------------------------------------------------------------------------------------


def notice(message: str) -> None:
    print(f"::notice::{message}")


def warn(message: str) -> None:
    print(f"::warning::{message}")


class Check:
    def __init__(self, api: Api, config: dict, event: dict, event_name: str):
        self.api = api
        self.repository = config["repository"]
        self.branch = config["signatures_branch"]
        self.path = config["signatures_path"]
        self.document_url = config["document_url"]
        self.sentence = config["sign_sentence"]
        self.allowlist = config["allowlist"]
        self.workflow_path = config["workflow_path"]
        self.event = event
        self.event_name = event_name

    # -- the pull request's commits ------------------------------------------------------------

    def committers(self, number: int) -> tuple[list, list]:
        """Everyone answerable for a commit in this pull request, after the allowlist."""
        commits = self.api.paginated(f"/repos/{self.repository}/pulls/{number}/commits")
        declared = self.api.get(f"/repos/{self.repository}/pulls/{number}")["commits"]
        if declared > len(commits):
            raise SystemExit(
                f"::error::This pull request has {declared} commits and the API will only list "
                f"{len(commits)} of them, so the licence cannot be checked on all of it. Please "
                "split it into smaller pull requests."
            )

        people, unattributable, seen = [], [], set()
        for commit in commits:
            user = attributed_user(commit)
            key = user.get("login") or f"{user.get('name')} <{user.get('email')}>"
            if key in seen:
                continue
            seen.add(key)
            if "login" in user:
                if not allowlisted(user["login"], self.allowlist):
                    people.append(user)
            else:
                unattributable.append(user)
        return people, unattributable

    # -- the record ----------------------------------------------------------------------------

    def read_record(self) -> tuple[dict, str | None]:
        try:
            result = self.api.get(
                f"/repos/{self.repository}/contents/{self.path}?ref={self.branch}"
            )
        except ApiError as error:
            if error.status == 404:
                return {"signedContributors": []}, None
            raise
        content = base64.b64decode(result["content"]).decode()
        return json.loads(content), result["sha"]

    def write_record(self, record: dict, sha: str | None, message: str) -> None:
        body = {
            "message": message,
            "content": base64.b64encode(
                (json.dumps(record, indent=2) + "\n").encode()
            ).decode(),
            "branch": self.branch,
        }
        if sha:
            body["sha"] = sha
        self.api.request("PUT", f"/repos/{self.repository}/contents/{self.path}", body)

    def record_signature(self, user: dict, comment: dict, number: int) -> None:
        """Append one agreement, retrying if someone else signed between the read and the write."""
        repository_id = self.event["repository"]["id"]
        for attempt in range(4):
            record, sha = self.read_record()
            signed = record.setdefault("signedContributors", [])
            if any(entry.get("id") == user["id"] for entry in signed):
                notice(f"@{user['login']} had already agreed; nothing to record.")
                return
            signed.append(signature(user, comment, repository_id, number))
            try:
                self.write_record(
                    record,
                    sha,
                    f"@{user['login']} has signed the CLA in {self.repository}#{number}",
                )
                notice(f"Recorded @{user['login']}'s agreement on `{self.branch}`.")
                return
            except ApiError as error:
                if error.status in (409, 422) and attempt < 3:
                    warn("The signature file moved under us; re-reading and trying again.")
                    continue
                raise SystemExit(
                    f"::error::Could not record the agreement on `{self.branch}`: {error}. "
                    f"That branch must not be protected by a ruleset."
                )

    # -- the comment ---------------------------------------------------------------------------

    def upsert_comment(self, number: int, body: str, create_if_missing: bool) -> None:
        comments = self.api.paginated(f"/repos/{self.repository}/issues/{number}/comments")
        mine = next((c for c in comments if MARKER in (c.get("body") or "")), None)
        if mine:
            if (mine.get("body") or "").strip() != body.strip():
                self.api.request(
                    "PATCH",
                    f"/repos/{self.repository}/issues/comments/{mine['id']}",
                    {"body": body},
                )
        elif create_if_missing:
            self.api.request(
                "POST", f"/repos/{self.repository}/issues/{number}/comments", {"body": body}
            )

    # -- turning a red required check green ------------------------------------------------------

    def rerun_failed_run(self, number: int) -> None:
        """After an agreement arrives by comment, re-run the pull request's own failed run.

        The required check hangs off the `pull_request_target` run, not off this comment's run,
        so without this the pull request stays red until something else pushes to it.
        """
        head = self.api.get(f"/repos/{self.repository}/pulls/{number}")["head"]["ref"]
        runs = self.api.get(
            f"/repos/{self.repository}/actions/runs"
            f"?event=pull_request_target&branch={urllib.parse.quote(head)}&per_page=100"
        )["workflow_runs"]
        mine = [run for run in runs if run.get("path") == self.workflow_path]
        if not mine:
            warn("No earlier pull_request_target run of this workflow to re-run.")
            return
        latest = mine[0]
        if latest.get("conclusion") != "failure":
            return
        try:
            self.api.request(
                "POST", f"/repos/{self.repository}/actions/runs/{latest['id']}/rerun", {}
            )
            notice(f"Re-running run {latest['id']} so the required check is reconsidered.")
        except ApiError as error:
            warn(
                f"Could not re-run run {latest['id']}: {error}. The check will clear on the next "
                "push to this pull request."
            )

    # -- the decision ----------------------------------------------------------------------------

    def run(self) -> int:
        signer = None
        if self.event_name == "pull_request_target":
            number = self.event["pull_request"]["number"]
            if self.event.get("action") == "closed":
                notice("The pull request is closed; nothing to check.")
                return 0
        elif self.event_name == "issue_comment":
            number = self.event["issue"]["number"]
            body = self.event["comment"].get("body") or ""
            if said(body, self.sentence):
                signer = self.event["comment"]
            elif not said(body, "recheck"):
                notice("The comment is neither the agreement nor `recheck`; nothing to check.")
                return 0
        else:
            raise SystemExit(f"::error::This check does not handle `{self.event_name}` events.")

        people, unattributable = self.committers(number)
        record, _ = self.read_record()
        signed_ids = {entry.get("id") for entry in record.get("signedContributors", [])}

        if signer is not None:
            # Only somebody this pull request is actually waiting on may be recorded. Anyone at
            # all may comment on a public pull request, and the record is a file in this
            # repository: without this, a passer-by could have a commit written to it by posting
            # the sentence. The archived action filtered the same way.
            user = {"login": signer["user"]["login"], "id": signer["user"]["id"]}
            if user["id"] in signed_ids:
                notice(f"@{user['login']} had already agreed; nothing to record.")
            elif not any(person["id"] == user["id"] for person in people):
                notice(
                    f"@{user['login']} has no commit in this pull request that is waiting on the "
                    "licence, so there is nothing to record against their name here."
                )
            else:
                self.record_signature(user, signer, number)
                record, _ = self.read_record()
                signed_ids = {e.get("id") for e in record.get("signedContributors", [])}

        unsigned = [user for user in people if user["id"] not in signed_ids]

        body = comment_body(unsigned, unattributable, self.document_url, self.sentence)
        self.upsert_comment(number, body, create_if_missing=bool(unsigned or unattributable))

        if unsigned or unattributable:
            names = ", ".join(
                [f"@{u['login']}" for u in unsigned]
                + [f"{u['name']} <{u['email']}>" for u in unattributable]
            )
            print(f"::error::The contributor licence is not agreed for: {names}")
            return 1

        notice("The contributor licence is agreed for every commit in this pull request.")
        if self.event_name == "issue_comment":
            self.rerun_failed_run(number)
        return 0


def main() -> int:
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
        event = json.load(handle)

    reference = os.environ.get("GITHUB_WORKFLOW_REF", "")
    workflow_path = ""
    if "/.github/workflows/" in reference:
        workflow_path = ".github/workflows/" + reference.split("/.github/workflows/")[1].split("@")[0]

    config = {
        "repository": os.environ["GITHUB_REPOSITORY"],
        "signatures_branch": os.environ["CLA_SIGNATURES_BRANCH"],
        "signatures_path": os.environ["CLA_SIGNATURES_PATH"],
        "document_url": os.environ["CLA_DOCUMENT_URL"],
        "sign_sentence": os.environ["CLA_SIGN_SENTENCE"],
        "allowlist": os.environ.get("CLA_ALLOWLIST", ""),
        "workflow_path": workflow_path,
    }
    api = Api(os.environ["CLA_TOKEN"])
    return Check(api, config, event, os.environ["GITHUB_EVENT_NAME"]).run()


if __name__ == "__main__":
    sys.exit(main())
