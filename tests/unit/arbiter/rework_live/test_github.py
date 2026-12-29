"""GitHub reads for one PR: visibility first, strict pagination, pinned heads (HOK-3643)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from src.arbiter.rework_live.features import body_at
from src.arbiter.rework_live.github import GitHubClient, GitHubError, parse_repo

HEAD = "a" * 40
TIP = "b" * 40


def _page(nodes, *, more=False, cursor=None):
    return {"pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": nodes}


def _commit(oid, message="change"):
    return {
        "commit": {
            "oid": oid,
            "message": message,
            "author": {"name": "Dev", "email": "d@x.io", "user": {"login": "dev"}},
        }
    }


def _repo(private=False, visibility="PUBLIC"):
    return {
        "isPrivate": private,
        "visibility": visibility,
        "diskUsage": 1000,
        "defaultBranchRef": {"name": "main", "target": {"oid": TIP}},
        "pullRequest": {
            "number": 5,
            "state": "OPEN",
            "isDraft": False,
            "createdAt": "2026-01-01T00:00:00Z",
            "headRefOid": HEAD,
            "baseRefName": "main",
            "author": {"login": "dev", "__typename": "User"},
        },
    }


def _evidence(commits):
    return {
        "number": 5,
        "createdAt": "2026-01-01T00:00:00Z",
        "mergedAt": None,
        "title": "T",
        "body": "B",
        "headRefName": "feature/x",
        "headRefOid": HEAD,
        "reviews": _page([]),
        "userContentEdits": _page([]),
        "commits": commits,
    }


def _client(handler):
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        calls.append(query)
        return handler(query)

    return GitHubClient("token", transport=httpx.MockTransport(respond)), calls


def _ok(repository):
    return httpx.Response(200, json={"data": {"repository": repository}})


def run(coro):
    return asyncio.run(coro)


def test_parse_repo_refuses_anything_but_owner_name():
    assert parse_repo("octo/hello-world") == ("octo", "hello-world")
    for bad in ("octo", "octo/..", "a/b/c", "octo/x.git", "https://github.com/a/b", ""):
        with pytest.raises(ValueError):
            parse_repo(bad)


def test_private_repository_is_refused_before_any_text_is_read():
    client, calls = _client(lambda q: _ok(_repo(private=True, visibility="PRIVATE")))
    with pytest.raises(GitHubError) as error:
        run(client.resolve_pr("octo/secret", 5))
    assert error.value.code == "private_repository"
    assert len(calls) == 1 and "title" not in calls[0] and "body" not in calls[0]


def test_resolve_pins_the_head():
    client, _ = _client(lambda q: _ok(_repo()))
    resolved = run(client.resolve_pr("octo/hello", 5))
    assert (resolved.head_sha, resolved.default_branch_sha, resolved.state) == (HEAD, TIP, "OPEN")


def test_missing_pr_and_rate_limits_map_to_codes():
    client, _ = _client(
        lambda q: httpx.Response(
            200, json={"data": {"repository": None}, "errors": [{"type": "NOT_FOUND"}]}
        )
    )
    with pytest.raises(GitHubError) as error:
        run(client.resolve_pr("octo/none", 5))
    assert error.value.code == "not_found"
    client, _ = _client(lambda q: httpx.Response(429))
    with pytest.raises(GitHubError) as error:
        run(client.resolve_pr("octo/hello", 5))
    assert (error.value.code, error.value.retryable) == ("github_rate_limited", True)


def test_unconfigured_token_fails_closed():
    with pytest.raises(GitHubError) as error:
        run(GitHubClient("").resolve_pr("octo/hello", 5))
    assert error.value.code == "github_unconfigured"


def _evidence_handler(first_commits, later_commits=None):
    def handle(query):
        if "timelineItems" in query:
            return _ok(
                {
                    "pr": {
                        "number": 5,
                        "timelineItems": _page(
                            [
                                {
                                    "__typename": "LabeledEvent",
                                    "createdAt": "2026-01-01T01:00:00Z",
                                    "label": {"name": "bug"},
                                },
                            ]
                        ),
                    }
                }
            )
        if "after:" in query:
            return _ok({"pr": {"commits": later_commits}})
        return _ok({"pr": _evidence(first_commits)})

    return handle


def test_capture_follows_every_page():
    resolved = run(_client(lambda q: _ok(_repo()))[0].resolve_pr("octo/hello", 5))
    client, calls = _client(
        _evidence_handler(
            _page([_commit("c" * 40)], more=True, cursor="p1"),
            _page([_commit(HEAD)]),
        )
    )
    evidence = run(client.capture_evidence(resolved))
    assert [c.oid for c in evidence.commits] == ["c" * 40, HEAD]
    assert evidence.label_events == [
        {"at": "2026-01-01T01:00:00Z", "action": "added", "label": "bug"}
    ]
    assert len(calls) == 3


def test_capture_refuses_a_head_that_moved():
    resolved = run(_client(lambda q: _ok(_repo()))[0].resolve_pr("octo/hello", 5))
    client, _ = _client(_evidence_handler(_page([_commit("d" * 40)])))
    with pytest.raises(GitHubError) as error:
        run(client.capture_evidence(resolved))
    assert error.value.code == "head_moved"


def test_capture_refuses_a_repeated_cursor():
    resolved = run(_client(lambda q: _ok(_repo()))[0].resolve_pr("octo/hello", 5))
    client, _ = _client(
        _evidence_handler(
            _page([_commit("c" * 40)], more=True, cursor="p1"),
            _page([_commit(HEAD)], more=True, cursor="p1"),
        )
    )
    with pytest.raises(GitHubError) as error:
        run(client.capture_evidence(resolved))
    assert error.value.code == "incomplete_evidence"


def _refused(*fields):
    """GitHub's answer to an App for a private repo: null nodes, and an error naming each."""
    evidence = {**_evidence(_page([_commit(HEAD)])), "lastEditedAt": "2026-01-02T00:00:00Z"}
    for field in fields:
        evidence[field] = _page([None])
    errors = [
        {"type": "FORBIDDEN", "path": ["repository", "pr", field, "nodes", 0], "message": "no"}
        for field in fields
    ]

    def handler(query):
        if "timelineItems" in query:
            return _ok({"pr": {"number": 5, "timelineItems": _page([])}})
        if "userContentEdits" in query:
            data = {"data": {"repository": {"pr": evidence}}, "errors": errors}
            return httpx.Response(200, json=data)
        return _ok(_repo())

    return _client(handler)[0]


def test_hidden_description_edits_do_not_stop_a_private_score():
    client = _refused("userContentEdits")
    evidence = run(client.capture_evidence(run(client.resolve_pr("octo/hello", 5))))
    assert evidence.body_edits == []
    assert body_at(evidence, "2026-01-03T00:00:00Z") == "B"
    # Edited after the moment being scored: the older text is unknown, never today's.
    assert body_at(evidence, "2026-01-01T12:00:00Z") is None


def test_any_other_refusal_still_fails():
    client = _refused("userContentEdits", "reviews")
    resolved = run(client.resolve_pr("octo/hello", 5))
    with pytest.raises(GitHubError) as error:
        run(client.capture_evidence(resolved))
    assert error.value.code == "github_error"
