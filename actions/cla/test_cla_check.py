#!/usr/bin/env python3
"""Tests for the contributor licence check. Standard library only; no network.

Run with `python3 -m unittest discover -s actions/cla` from the repository root, which is also
what CI does.
"""

import base64
import json
import re
import unittest

import cla_check
from cla_check import Api, ApiError, Check, allowlisted, attributed_user, comment_body, matches, said, signature

SENTENCE = "I have read the Contributor License Agreement in CLA.md and I agree to it."
DOCUMENT = "https://github.com/GLODI-Engineering/spice-lsp/blob/master/CLA.md"
REPO = "GLODI-Engineering/spice-lsp"


def linked(login, user_id):
    return {"author": {"login": login, "id": user_id}, "committer": {"login": login, "id": user_id},
            "commit": {"author": {"name": login, "email": f"{login}@example.invalid"}}}


def unlinked(name, email):
    return {"author": None, "committer": None, "commit": {"author": {"name": name, "email": email}}}


class FakeApi(Api):
    """Just enough of GitHub to drive the check, and a log of every write it made."""

    def __init__(self, commits=(), record=None, comments=(), runs=(), declared=None,
                 conflicts=0):
        super().__init__("token-not-used")
        self.commits = list(commits)
        self.declared = len(self.commits) if declared is None else declared
        self.record = record
        self.record_sha = "sha-0" if record is not None else None
        self.comments = [dict(c) for c in comments]
        self.runs = list(runs)
        self.conflicts = conflicts
        self.writes = []
        self.reruns = []
        self.next_id = 1000

    def request(self, method, path, body=None):
        bare = path.split("?")[0]
        query = dict(re.findall(r"(\w+)=([^&]*)", path.split("?")[1] if "?" in path else ""))

        if method == "GET" and bare.endswith("/commits"):
            page, per = int(query.get("page", 1)), int(query.get("per_page", 100))
            return self.commits[(page - 1) * per: page * per]
        if method == "GET" and re.fullmatch(rf"/repos/{REPO}/pulls/\d+", bare):
            return {"commits": self.declared, "head": {"ref": "a-branch"}}
        if method == "GET" and "/contents/" in bare:
            if self.record is None:
                raise ApiError(404, "Not Found")
            return {"content": base64.b64encode(self.record.encode()).decode(),
                    "sha": self.record_sha}
        if method == "PUT" and "/contents/" in bare:
            if self.conflicts:
                self.conflicts -= 1
                raise ApiError(409, "conflict")
            self.writes.append(body)
            self.record = base64.b64decode(body["content"]).decode()
            self.record_sha = f"sha-{len(self.writes)}"
            return {}
        if method == "GET" and bare.endswith("/comments"):
            return list(self.comments)
        if method == "POST" and bare.endswith("/comments"):
            self.next_id += 1
            self.comments.append({"id": self.next_id, "body": body["body"]})
            return self.comments[-1]
        if method == "PATCH" and "/issues/comments/" in bare:
            target = int(bare.rsplit("/", 1)[1])
            for comment in self.comments:
                if comment["id"] == target:
                    comment["body"] = body["body"]
            return {}
        if method == "GET" and bare.endswith("/actions/runs"):
            return {"workflow_runs": list(self.runs)}
        if method == "POST" and bare.endswith("/rerun"):
            self.reruns.append(bare)
            return {}
        raise AssertionError(f"the check made an unexpected call: {method} {path}")

    # The signature file as the check left it.
    def signed_logins(self):
        return [entry["name"] for entry in json.loads(self.record)["signedContributors"]]


def check(api, event_name, event, allowlist="Elvis-codeur,*[bot],web-flow"):
    config = {"repository": REPO, "signatures_branch": "cla-signatures",
              "signatures_path": "signatures/version1/cla.json", "document_url": DOCUMENT,
              "sign_sentence": SENTENCE, "allowlist": allowlist,
              "workflow_path": ".github/workflows/cla.yml"}
    event = dict(event)
    event.setdefault("repository", {"id": 77})
    return Check(api, config, event, event_name)


def opened(number=26):
    return {"action": "opened", "pull_request": {"number": number}}


def commented(body, login="outsider", user_id=5, number=26):
    return {"action": "created", "issue": {"number": number},
            "comment": {"id": 900, "created_at": "2026-12-19T12:00:00Z", "body": body,
                        "user": {"login": login, "id": user_id}}}


EMPTY = '{\n   "signedContributors": []\n}'


class Patterns(unittest.TestCase):
    def test_a_plain_login_matches_only_itself(self):
        self.assertTrue(matches("Elvis-codeur", "Elvis-codeur"))
        self.assertFalse(matches("Elvis-codeur-2", "Elvis-codeur"))

    def test_a_star_is_anchored_at_both_ends(self):
        # The archived action built an unanchored regex here, so `bot*` matched `robot-x`.
        self.assertFalse(matches("robot-x", "bot*"))
        self.assertTrue(matches("bot-x", "bot*"))

    def test_brackets_are_literal_so_bot_accounts_can_be_named(self):
        self.assertTrue(matches("dependabot[bot]", "*[bot]"))
        self.assertTrue(matches("github-actions[bot]", "*[bot]"))
        self.assertFalse(matches("dependabot", "*[bot]"))
        # fnmatch would read `[bot]` as a character class and match this; we must not.
        self.assertFalse(matches("dependabott", "*[bot]"))

    def test_an_empty_pattern_matches_nothing(self):
        self.assertFalse(matches("", ""))
        self.assertFalse(allowlisted("someone", ""))

    def test_the_allowlist_is_a_comma_separated_list_with_spaces_allowed(self):
        self.assertTrue(allowlisted("web-flow", "Elvis-codeur, *[bot], web-flow"))
        self.assertFalse(allowlisted("outsider", "Elvis-codeur, *[bot], web-flow"))


class Sentence(unittest.TestCase):
    def test_the_sentence_is_matched_trimmed_and_case_folded(self):
        self.assertTrue(said(f"  {SENTENCE}  ", SENTENCE))
        self.assertTrue(said(SENTENCE.lower(), SENTENCE))
        self.assertTrue(said(SENTENCE.upper(), SENTENCE))

    def test_a_sentence_with_anything_added_is_not_the_sentence(self):
        self.assertFalse(said(SENTENCE + " I think.", SENTENCE))
        self.assertFalse(said("I agree", SENTENCE))


class Attribution(unittest.TestCase):
    def test_a_linked_author_is_the_author(self):
        self.assertEqual(attributed_user(linked("outsider", 5)), {"login": "outsider", "id": 5})

    def test_the_committer_stands_in_for_an_unlinked_author(self):
        commit = linked("outsider", 5)
        commit["author"] = None
        self.assertEqual(attributed_user(commit), {"login": "outsider", "id": 5})

    def test_a_commit_linked_to_nobody_is_named_by_its_email_address(self):
        user = attributed_user(unlinked("A Name", "nobody@example.invalid"))
        self.assertEqual(user, {"name": "A Name", "email": "nobody@example.invalid"})
        self.assertNotIn("id", user)


class Comment(unittest.TestCase):
    def test_the_request_names_who_must_agree_and_what_to_post(self):
        body = comment_body([{"login": "outsider", "id": 5}], [], DOCUMENT, SENTENCE)
        self.assertIn("@outsider", body)
        self.assertIn(SENTENCE, body)
        self.assertIn(DOCUMENT, body)
        self.assertIn("not a copyright assignment", body)
        self.assertTrue(body.startswith(cla_check.MARKER))

    def test_an_unattributable_commit_is_explained_rather_than_left_a_mystery(self):
        body = comment_body([], [{"name": "A Name", "email": "nobody@example.invalid"}],
                            DOCUMENT, SENTENCE)
        self.assertIn("nobody@example.invalid", body)
        self.assertIn("not attributed to any GitHub account", body)
        self.assertNotIn(SENTENCE, body)

    def test_the_settled_comment_says_so_and_asks_for_nothing(self):
        body = comment_body([], [], DOCUMENT, SENTENCE)
        self.assertIn("is agreed for every commit", body)
        self.assertNotIn(SENTENCE, body)


class Record(unittest.TestCase):
    def test_a_signature_carries_the_fields_the_archived_action_wrote(self):
        entry = signature({"login": "outsider", "id": 5},
                          {"id": 900, "created_at": "2026-12-19T12:00:00Z"}, 77, 26)
        self.assertEqual(list(entry), ["name", "id", "comment_id", "created_at", "repoId",
                                       "pullRequestNo"])
        self.assertEqual(entry["name"], "outsider")
        self.assertEqual(entry["pullRequestNo"], 26)


class PullRequestTarget(unittest.TestCase):
    def test_an_allowlisted_author_passes_and_is_not_commented_at(self):
        api = FakeApi(commits=[linked("Elvis-codeur", 1)], record=EMPTY)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 0)
        self.assertEqual(api.comments, [])
        self.assertEqual(api.writes, [])

    def test_an_unsigned_outsider_fails_and_is_asked_once(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 1)
        self.assertEqual(len(api.comments), 1)
        self.assertIn("@outsider", api.comments[0]["body"])

    def test_the_same_person_in_many_commits_is_asked_once(self):
        api = FakeApi(commits=[linked("outsider", 5)] * 3, record=EMPTY)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 1)
        self.assertEqual(api.comments[0]["body"].count("@outsider"), 1)

    def test_an_earlier_agreement_covers_a_later_pull_request(self):
        record = json.dumps({"signedContributors": [
            {"name": "outsider", "id": 5, "comment_id": 1, "created_at": "2026-01-01T00:00:00Z",
             "repoId": 77, "pullRequestNo": 20}]})
        api = FakeApi(commits=[linked("outsider", 5)], record=record)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 0)
        self.assertEqual(api.writes, [])

    def test_an_unattributable_commit_fails_the_check(self):
        api = FakeApi(commits=[unlinked("A Name", "nobody@example.invalid")], record=EMPTY)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 1)
        self.assertIn("nobody@example.invalid", api.comments[0]["body"])

    def test_a_pull_request_too_long_to_list_is_refused_rather_than_half_checked(self):
        # The archived action asked for the first 100 commits and never looked past them.
        api = FakeApi(commits=[linked("outsider", 5)] * 250, record=EMPTY, declared=300)
        with self.assertRaises(SystemExit) as raised:
            check(api, "pull_request_target", opened()).run()
        self.assertIn("split it into smaller pull requests", str(raised.exception))

    def test_more_than_one_page_of_commits_is_read(self):
        commits = [linked(f"person{n}", n) for n in range(1, 151)]
        api = FakeApi(commits=commits, record=EMPTY)
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 1)
        self.assertIn("@person150", api.comments[0]["body"])

    def test_a_closed_pull_request_is_left_alone(self):
        api = FakeApi()
        event = opened()
        event["action"] = "closed"
        self.assertEqual(check(api, "pull_request_target", event).run(), 0)

    def test_the_settled_comment_replaces_the_request_rather_than_adding_to_it(self):
        record = json.dumps({"signedContributors": [
            {"name": "outsider", "id": 5, "comment_id": 1, "created_at": "2026-01-01T00:00:00Z",
             "repoId": 77, "pullRequestNo": 26}]})
        asked = comment_body([{"login": "outsider", "id": 5}], [], DOCUMENT, SENTENCE)
        api = FakeApi(commits=[linked("outsider", 5)], record=record,
                      comments=[{"id": 1, "body": asked}])
        self.assertEqual(check(api, "pull_request_target", opened()).run(), 0)
        self.assertEqual(len(api.comments), 1)
        self.assertIn("is agreed for every commit", api.comments[0]["body"])


class IssueComment(unittest.TestCase):
    def test_the_sentence_from_a_contributor_is_recorded_and_clears_the_check(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY,
                      runs=[{"id": 42, "path": ".github/workflows/cla.yml",
                             "conclusion": "failure"}])
        self.assertEqual(check(api, "issue_comment", commented(SENTENCE)).run(), 0)
        self.assertEqual(api.signed_logins(), ["outsider"])
        self.assertEqual(api.reruns, [f"/repos/{REPO}/actions/runs/42/rerun"])

    def test_the_sentence_is_accepted_with_other_capitals_and_stray_spaces(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY)
        event = commented(f"  {SENTENCE.upper()} ")
        self.assertEqual(check(api, "issue_comment", event).run(), 0)
        self.assertEqual(api.signed_logins(), ["outsider"])

    def test_a_passer_by_who_posts_the_sentence_is_not_written_to_the_record(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY)
        event = commented(SENTENCE, login="passer-by", user_id=99)
        self.assertEqual(check(api, "issue_comment", event).run(), 1)
        self.assertEqual(api.writes, [])

    def test_signing_twice_writes_once(self):
        record = json.dumps({"signedContributors": [
            {"name": "outsider", "id": 5, "comment_id": 1, "created_at": "2026-01-01T00:00:00Z",
             "repoId": 77, "pullRequestNo": 26}]})
        api = FakeApi(commits=[linked("outsider", 5)], record=record)
        self.assertEqual(check(api, "issue_comment", commented(SENTENCE)).run(), 0)
        self.assertEqual(api.writes, [])

    def test_recheck_decides_again_without_recording_anything(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY)
        self.assertEqual(check(api, "issue_comment", commented("recheck")).run(), 1)
        self.assertEqual(api.writes, [])

    def test_any_other_comment_is_ignored(self):
        api = FakeApi()
        self.assertEqual(check(api, "issue_comment", commented("looks good to me")).run(), 0)

    def test_a_signature_that_races_another_is_retried_not_lost(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY, conflicts=2)
        self.assertEqual(check(api, "issue_comment", commented(SENTENCE)).run(), 0)
        self.assertEqual(api.signed_logins(), ["outsider"])

    def test_a_signature_that_cannot_be_written_stops_the_check_loudly(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY, conflicts=99)
        with self.assertRaises(SystemExit) as raised:
            check(api, "issue_comment", commented(SENTENCE)).run()
        self.assertIn("must not be protected", str(raised.exception))

    def test_a_missing_record_is_created_by_the_first_signature(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=None)
        self.assertEqual(check(api, "issue_comment", commented(SENTENCE)).run(), 0)
        self.assertEqual(api.signed_logins(), ["outsider"])
        self.assertNotIn("sha", api.writes[0])


class RecordFormat(unittest.TestCase):
    def test_what_is_written_is_still_the_shape_the_archived_action_reads(self):
        api = FakeApi(commits=[linked("outsider", 5)], record=EMPTY)
        check(api, "issue_comment", commented(SENTENCE)).run()
        written = json.loads(api.record)
        self.assertEqual(list(written), ["signedContributors"])
        self.assertEqual(written["signedContributors"][0]["id"], 5)
        self.assertTrue(api.record.endswith("\n"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
