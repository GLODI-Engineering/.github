# The contributor licence check

Asks a pull request's contributors to agree to the repository's `CLA.md` in a comment, records the
agreement in the repository, and refuses the pull request while anyone is unsigned.

Every public repository in this organisation uses it, and in each one the job it runs in,
**The contributor licence is agreed**, is a required status check on the default branch.

## Why this exists

It replaces [`contributor-assistant/github-action`][archived], which did the same job until that
repository was archived and made read-only on 2026-03-23. Its last release, v2.6.1 of 2024-09-26,
declares `using: "node20"`, and GitHub is withdrawing that runtime; every run of ours carried a
deprecation warning saying it was being forced onto Node.js 24. With the check now required, the day
the shim goes is the day no outside contribution can be merged in any of the eight repositories.

This action is `using: composite`. It declares no JavaScript runtime, so there is no runtime under it
to deprecate: a `python3` script over the REST API, standard library only, nothing bundled.

[archived]: https://github.com/contributor-assistant/github-action

## Using it

```yaml
      - uses: GLODI-Engineering/.github/actions/cla@<commit sha>
        with:
          token: ${{ secrets.GITHUB_TOKEN }}
          document-url: https://github.com/GLODI-Engineering/<repo>/blob/<default branch>/CLA.md
          sign-sentence: I have read the Contributor License Agreement in CLA.md and I agree to it.
          allowlist: Elvis-codeur,*[bot],web-flow
```

The calling workflow must run on `pull_request_target` and `issue_comment`, must declare
`contents: write`, `pull-requests: write` and `actions: write`, and needs a repository Actions event
policy allowing `pull_request_target`, which GitHub restricts on public repositories by default.

| Input | Default | What it is |
| --- | --- | --- |
| `token` | — | `secrets.GITHUB_TOKEN`. |
| `document-url` | — | Link to the `CLA.md` the comment points a contributor at. |
| `sign-sentence` | — | The sentence a contributor posts to agree. Must be the same sentence as the one in `CLA.md` and the one the workflow filters comments on. |
| `allowlist` | empty | Logins never asked to agree. `*` matches any run of characters; patterns are **anchored**. |
| `signatures-branch` | `cla-signatures` | Where the record lives. Must not be protected by a ruleset. |
| `signatures-path` | `signatures/version1/cla.json` | The record. |

## The record

`signatures/version1/cla.json` on `cla-signatures`, in the shape the archived action wrote:

```json
{
  "signedContributors": [
    {
      "name": "a-login",
      "id": 1234567,
      "comment_id": 7864335228,
      "created_at": "2026-12-19T12:00:00Z",
      "repoId": 1012345678,
      "pullRequestNo": 26
    }
  ]
}
```

Kept byte-compatible on purpose, so this action and the archived one can be swapped for each other
in either direction without touching the record. Matching is on `id`, never on the login, because a
login can be changed and an account id cannot.

The record is on a branch of its own because the default branch's ruleset requires every change to
arrive through a pull request, and a workflow's `GITHUB_TOKEN` is not one of its bypass actors.
Making Actions a bypass actor would let every workflow in the repository push to the default branch.

## What it does differently

All five of these are faults in the archived action, read out of its source at the pinned commit:

1. **It reads every commit.** `src/graphql.ts` asked for `commits(first: 100)` and never followed
   `pageInfo.hasNextPage`, so a pull request with more than 100 commits was checked on its first 100
   only. This one paginates, and where a pull request has more commits than the API will list at all
   it says so and fails rather than passing on a subset.
2. **Allowlist patterns are anchored.** `src/checkAllowList.ts` built `new RegExp(...)` and called
   `.test()`, which is unanchored, so `bot*` matched `robot-x`. Here `[` and `]` are literal too,
   which `fnmatch` would not give: hence `*[bot]`, which matches `dependabot[bot]` exactly, where
   the old `bot*` matched it only by accident of being unanchored.
3. **An unattributable commit is explained.** A commit whose author email is on no GitHub account
   got `id: ''` there, which could never equal a signature's id, so such a pull request could never
   pass and nothing said why. Here the comment names the address and says to add it to an account.
4. **The sentence is matched the same way everywhere.** The archived action compared it after
   `trim().toLowerCase()`, but our workflows' `if:` compared the comment body byte for byte, so a
   contributor who capitalised differently never even started the job. Both now trim and case-fold.
5. **A signature that races another is retried.** Two contributors agreeing at once could lose one
   of the two, the second write being made against a stale blob SHA.

One thing it deliberately keeps: only a contributor the pull request is actually waiting on can be
recorded. Anyone may comment on a public pull request, and the record is a file in the repository.

## Tests

```bash
cd actions/cla && python3 -m unittest discover -v
```

Standard library only, no network: `FakeApi` stands in for GitHub and keeps a log of every write,
so each test can assert what reached the repository. CI runs them on every pull request here.
