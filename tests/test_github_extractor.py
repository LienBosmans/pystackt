"""Offline tests for the GitHub extractor and the OCEL 2.0 export. No token or network needed: the GitHub
boundary is replaced by fake payloads shaped like GitHub's REST responses.

Run from the repository root:  python -m unittest discover -s tests
"""
import base64
from contextlib import closing, redirect_stdout
import io
import os
import re
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
from github.GithubException import GithubException, UnknownObjectException
import requests
from urllib3.exceptions import MaxRetryError

import pystackt
import pystackt.extractors.github as extractor
import pystackt.extractors.github.get_data as get_data
import pystackt.extractors.github.map_data as mapper

ALICE = {"id": 1, "login": "alice", "html_url": "https://github.com/alice", "type": "User"}
BOB = {"id": 2, "login": "bob", "html_url": "https://github.com/bob", "type": "User"}
GONE = {"id": 3, "login": "gone", "html_url": "https://github.com/gone", "type": "User"}
BROKEN = {"id": 4, "login": "broken", "html_url": "https://github.com/broken", "type": "User"}
PROFILES = {1: dict(ALICE, created_at="2020-01-01T00:00:00Z"), 2: dict(BOB, created_at="2021-01-01T00:00:00Z")}


def issue(number, created, events, user=ALICE, **extra):
    data = {"number": number, "title": f"issue {number}", "timeline_url": f"https://api.github.com/{number}/timeline",
            "created_at": created, "author_association": "MEMBER", "user": user, **extra}
    return SimpleNamespace(raw_data=data, timeline=events)


def commit(sha, date):
    return {"event": "committed", "sha": sha, "message": f"commit {sha}", "html_url": f"https://github.com/c/{sha}",
            "committer": {"date": date, "name": "Alice", "email": "alice@example.org"}}


# Newest first, as the listing returns them.
ISSUES = [
    issue(4, "2024-03-01T00:00:00Z", [
        {"event": "labeled", "created_at": "2024-03-01T01:00:00Z", "actor": ALICE, "label": {"name": "bug"}},
        {"event": "commented", "created_at": "2024-03-01T02:00:00Z", "actor": BROKEN},   # profile lookup fails
        {"event": "closed", "created_at": "2024-03-01T03:00:00Z", "actor": ALICE},
    ]),
    issue(3, "2024-02-01T00:00:00Z", [
        {"event": "commented", "created_at": "2024-02-01T01:00:00Z", "actor": GONE},     # deleted account (404)
        {"event": "cross-referenced", "created_at": "2024-02-01T01:30:00Z", "actor": BOB,
         "source": {"issue": {"html_url": "https://github.com/other/repo/pull/9", "number": 9, "title": "Fix rendering",
                    "state": "closed", "created_at": "2024-01-01T08:00:00Z", "closed_at": "2024-01-01T20:00:00Z",
                    "user": BOB, "pull_request": {"merged_at": "2024-01-01T20:00:00Z"}, "repository": {"full_name": "other/repo"}}}},   # the same external PR as on #2: one object
        {"event": "cross-referenced", "created_at": "2024-02-01T01:40:00Z", "actor": ALICE,
         "source": {"issue": {"html_url": "https://github.com/owner/repo/issues/99", "number": 99, "state": "open",
                               "repository": {"full_name": "owner/repo"}}}},   # in this repository, not extracted
        {"event": "closed", "created_at": "2024-02-01T02:00:00Z", "actor": ALICE, "state_reason": "not_planned"},
    ]),
    issue(2, "2024-01-02T00:00:00Z", [
        commit("abc", "2024-01-01T12:00:00Z"),
        {"event": "labeled", "created_at": "2024-01-02T00:30:00Z", "actor": ALICE, "label": {"name": "enhancement"}},
        {"event": "reviewed", "submitted_at": "2024-01-02T01:00:00Z", "user": BOB, "state": "approved",
         "author_association": "MEMBER"},
        {"event": "cross-referenced", "created_at": "2024-01-02T02:00:00Z", "actor": BOB,
         "source": {"issue": {"html_url": "https://github.com/other/repo/pull/9", "number": 9, "title": "Fix rendering",
                    "state": "closed", "created_at": "2024-01-01T08:00:00Z", "closed_at": "2024-01-01T20:00:00Z",
                    "user": BOB, "pull_request": {"merged_at": "2024-01-01T20:00:00Z"}, "repository": {"full_name": "other/repo"}}}},
        {"event": "milestoned", "created_at": "2024-01-02T03:00:00Z", "actor": ALICE, "milestone": {"title": "v1"}},
        {"event": "merged", "created_at": "2024-01-02T04:00:00Z", "actor": ALICE, "commit_id": "fff"},
        {"event": "closed", "created_at": "2024-01-02T04:00:00Z", "actor": ALICE, "commit_id": "fff"},
    ], pull_request={"url": "x"}),
    issue(1, "2024-01-01T00:00:00Z", [
        commit("abc", "2024-01-01T12:00:00Z"),   # the same commit as in #2
        {"event": "cross-referenced", "created_at": "2024-01-02T05:00:00Z", "actor": ALICE,
         "source": {"issue": {"html_url": "https://github.com/owner/repo/pull/2", "number": 2,
                              "repository": {"full_name": "owner/repo"}}}},   # made by #2, which is extracted
        {"event": "closed", "created_at": "2024-01-03T00:00:00Z", "actor": ALICE},
    ], pull_request={"url": "y"}, milestone={"title": "v1"}, state_reason="completed"),
]


def fake_profile(user_id, token):
    if user_id == BROKEN["id"]:
        raise GithubException(500, {"message": "server error"}, None)
    return PROFILES.get(user_id)   # None for the deleted account, as _get_user_data returns on a 404


class FakeHeads(dict):
    """Pull request branches as `_get_pull_heads` gives them, read in full."""
    error = None

    def read_down_to(self, number):
        pass


def extract(folder, issues=None, events=None, heads=None, releases=(), enrich=lambda repo, batch: None,
            repository="owner/repo", given="owner/repo", **options):
    """An extraction of fake items. The step that adds what REST payloads lack (`_enrich_batch`) does nothing by default:
    the fake payloads carry what it would add. `repository` is the repository's full name as GitHub gives it, `given`
    the name the extraction is asked for. `releases` is a list, or a function of the time of the earliest merge, as
    `_get_releases` takes it."""
    db = os.path.join(folder, "log.duckdb")
    issues = ISSUES if issues is None else issues
    events = events or (lambda item: [SimpleNamespace(raw_data=e) for e in item.timeline])
    get_releases = releases if callable(releases) else lambda merged_since: list(releases)
    with patch.object(extractor, "_connect_to_github_repo", lambda *args: SimpleNamespace(full_name=repository, _requester=None)), \
         patch.object(extractor, "_get_issues", lambda repo, max_issues, only_closed=True, skipped=None: (issues, len(issues))), \
         patch.object(extractor, "_get_events", events), \
         patch.object(extractor, "_get_pull_heads", lambda repo: heads if isinstance(heads, FakeHeads) else FakeHeads(heads or {})), \
         patch.object(extractor, "_get_releases", lambda repo, merged_since: get_releases(merged_since)), \
         patch.object(extractor, "_enrich_batch", enrich), \
         patch.object(mapper, "_get_user_data", fake_profile):
        summary = pystackt.get_github_log("offline", *given.split("/"), None, quack_db=db, **options)
    return db, summary


def rows(db, sql):
    with duckdb.connect(db, read_only=True) as con:
        return con.sql(sql).fetchall()


class GetDataTest(unittest.TestCase):
    def test_listing_payload_is_used_without_completion(self):
        class ListedIssue:
            _rawData = {"number": 7}

            @property
            def raw_data(self):
                raise AssertionError("would send an extra GET /issues/7")
        self.assertEqual(get_data._get_issue_data(ListedIssue()), {"number": 7})

    def test_lazy_issue_is_completed(self):
        class LazyIssue:
            _rawData = {"url": "/repos/o/r/issues/7"}   # what a lazy client's get_issue(7) holds before completion
            raw_data = {"number": 7, "url": "/repos/o/r/issues/7"}
        self.assertEqual(get_data._get_issue_data(LazyIssue()), {"number": 7, "url": "/repos/o/r/issues/7"})

    def test_deleted_account_returns_none(self):
        class Client:
            def get_user_by_id(self, user_id):
                raise UnknownObjectException(404, {"message": "Not Found"}, None)
        with patch.object(get_data, "_github_client", lambda token: Client()):
            self.assertIsNone(get_data._get_user_data(3, "token"))

    def test_client_is_reused(self):
        get_data._github_client.cache_clear()
        self.assertIs(get_data._github_client("token"), get_data._github_client("token"))

    def test_client_repeats_broken_reads(self):
        """The connection class is a private attribute of PyGithub's requester: this fails if PyGithub renames it."""
        get_data._github_client.cache_clear()
        connection = get_data._github_client("token").requester._Requester__createConnection()
        self.assertIsInstance(connection, get_data._RepeatingConnection)
        get_data._github_client.cache_clear()


class CommitCompletionTest(unittest.TestCase):
    """A pull request whose timeline lists COMMITS_LISTED commits gets the others from the comparison of base and head."""

    def test_commits_past_the_listing_limit_are_added(self):
        calls = []

        class Requester:
            def requestJsonAndCheck(self, verb, url, parameters=None):
                calls.append(url)
                if url.endswith("/pulls/7"):
                    return {}, {"base": {"sha": "b0"}, "head": {"sha": "h9"}, "commits": 3}
                page = {"/repos/o/r/compare/b0...h9": ("a1", "a2"), "next": ("a3",)}[url]
                headers = {"link": '<next>; rel="next"'} if url != "next" else {}
                return headers, {"commits": [{"sha": s, "html_url": f"https://github.com/o/r/commit/{s}",
                                              "commit": {"message": s, "author": {"date": "2024-01-01T00:00:00Z"},
                                                         "committer": {"name": "A", "email": "a@x", "date": "2024-01-01T00:00:00Z"}}}
                                             for s in page]}

        item = SimpleNamespace(_rawData={"number": 7, "pull_request": {}}, url="https://api.github.com/repos/o/r/issues/7",
                               _requester=Requester())
        events = [SimpleNamespace(raw_data={"event": "committed", "sha": "a1"}),
                  SimpleNamespace(raw_data={"event": "commented", "created_at": "2024-01-02T00:00:00Z"})]
        get_data._reset_completion()
        out = [e.raw_data for e in get_data._complete_commits(item, events)]
        self.assertEqual([e.get("sha") for e in out], ["a1", "a2", "a3", None])
        self.assertEqual({e.get("completed_from") for e in out[1:3]}, {"compare"})
        self.assertEqual(out[1]["committer"]["date"], "2024-01-01T00:00:00Z")
        self.assertEqual(get_data._completion["commits_added"], {7: 2})
        self.assertEqual(get_data._completion["commits_unmatched"], {})
        self.assertEqual(calls, ["/repos/o/r/pulls/7", "/repos/o/r/compare/b0...h9", "next"])
        get_data._reset_completion()

    def test_completion_starts_at_the_listing_limit(self):
        completed = []
        for n in (get_data.COMMITS_LISTED - 1, get_data.COMMITS_LISTED):
            timeline = [SimpleNamespace(raw_data={"event": "committed", "sha": str(i)}) for i in range(n)]
            item = SimpleNamespace(_rawData={"number": 7, "state": "open", "pull_request": {}}, get_timeline=lambda t=timeline: t)
            with patch.object(get_data, "_complete_commits", lambda issue, events: completed.append(len(events)) or events):
                get_data._get_events(item)
        self.assertEqual(completed, [get_data.COMMITS_LISTED])


class RetryTest(unittest.TestCase):
    """A rate limit answered with 429 is waited out until the reset, as GithubRetry does for 403."""

    def backoff(self, headers):
        from urllib3.response import HTTPResponse
        retry = get_data._Retry(total=3, backoff_factor=get_data.RETRY_BACKOFF)
        return retry.increment("GET", "/x", response=HTTPResponse(status=429, headers=headers)).get_backoff_time()

    def test_primary_limit_waits_until_the_reset(self):
        import time
        wait = self.backoff({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 100)})
        self.assertTrue(95 <= wait <= 102, wait)

    def test_other_429_waits_like_a_secondary_limit(self):
        self.assertEqual(self.backoff({}), 60)

    def test_retry_after_is_left_to_urllib3(self):
        self.assertEqual(self.backoff({"Retry-After": "7"}), 0)


class RepeatingConnectionTest(unittest.TestCase):
    def connection(self, replies):
        def get(url, **kwargs):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            response = requests.Response()
            response.status_code, response._content = 200, b"{}"
            return response
        connection = get_data._RepeatingConnection("api.github.com")
        connection.session.get = get
        connection.request("GET", "/repos/o/r/issues/1/timeline", None, {})
        return connection

    def test_broken_reads_are_repeated(self):
        connection = self.connection([requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead"),
                                      requests.exceptions.ConnectionError("Read timed out"), "ok"])
        with patch.object(get_data.time, "sleep") as sleep:
            self.assertEqual(connection.getresponse().status, 200)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10])

    def test_repeats_end(self):
        broken = [requests.exceptions.ChunkedEncodingError("Connection broken") for _ in range(get_data.BROKEN_READ_ATTEMPTS)]
        connection = self.connection(broken)
        with patch.object(get_data.time, "sleep") as sleep, self.assertRaises(requests.exceptions.ChunkedEncodingError):
            connection.getresponse()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10, 20, 40])

    def test_errors_after_urllib3_repeats_are_raised_at_once(self):
        connection = self.connection([requests.exceptions.ConnectionError(MaxRetryError(None, "/x")), "ok"])
        with patch.object(get_data.time, "sleep") as sleep, self.assertRaises(requests.exceptions.ConnectionError):
            connection.getresponse()
        sleep.assert_not_called()


class BatchProfileTest(unittest.TestCase):
    """Accounts seen in fetched timelines are looked up together (GraphQL `nodes`). Anything GraphQL does not
    confirm falls back to `GET /user/{id}`."""

    def setUp(self):
        get_data._reset_profile_cache()
        self.posts, self.rest = [], []
        test = self

        class Requester:
            graphql_url = "https://api.github.com/graphql"

            def requestJsonAndCheck(self, verb, url, input=None):
                test.posts.append(input["variables"]["ids"])
                nodes = {"N1": {"__typename": "User", "databaseId": 1, "createdAt": "2020-01-01T00:00:00Z"},
                         "N2": {"__typename": "User", "databaseId": 2, "createdAt": "2021-01-01T00:00:00Z"},
                         "N5": {"__typename": "Bot", "databaseId": 5, "createdAt": "2019-01-01T00:00:00Z"}}  # type differs
                return {}, {"data": {"nodes": [nodes.get(i) for i in input["variables"]["ids"]]},
                            "errors": [{"type": "NOT_FOUND"}]}

        class Client:
            requester = Requester()

            def get_user_by_id(self, user_id):
                test.rest.append(user_id)
                if user_id == 5:
                    return SimpleNamespace(raw_data={"id": 5, "login": "app", "type": "User", "created_at": "2018-01-01T00:00:00Z"})
                raise UnknownObjectException(404, {"message": "Not Found"}, None)
        self.client = patch.object(get_data, "_github_client", lambda token: Client())
        self.client.start()

    def tearDown(self):
        self.client.stop()
        get_data._reset_profile_cache()

    def test_one_request_for_all_accounts_of_a_batch(self):
        timeline = [SimpleNamespace(raw_data={"event": "commented", "actor": dict(BOB, node_id="N2")}),
                    SimpleNamespace(raw_data={"event": "commented", "actor": dict(GONE, node_id="N3")}),
                    SimpleNamespace(raw_data={"event": "commented", "actor": {"id": 5, "node_id": "N5", "type": "User"}})]
        get_data._register_accounts({"user": dict(ALICE, node_id="N1")}, timeline)
        self.assertEqual(get_data._get_user_data(1, "token"), PROFILES[1])
        self.assertEqual(get_data._get_user_data(2, "token"), PROFILES[2])
        self.assertEqual(self.posts, [["N1", "N2", "N3", "N5"]])
        self.assertIsNone(get_data._get_user_data(3, "token"))          # not found by GraphQL: REST says 404
        self.assertEqual(get_data._get_user_data(5, "token")["created_at"], "2018-01-01T00:00:00Z")  # type mismatch: REST
        self.assertEqual(self.rest, [3, 5])
        self.assertEqual(len(self.posts), 1)

    def test_cross_reference_authors_are_registered(self):
        event = SimpleNamespace(raw_data={"event": "cross-referenced", "actor": dict(BOB, node_id="N2"),
                                          "source": {"issue": {"user": {"id": 6, "node_id": "N6", "type": "User"}}}})
        get_data._register_accounts({"user": dict(ALICE, node_id="N1")}, [event])
        self.assertEqual(sorted(get_data._pending), [1, 2, 6])

    def test_timeline_error_is_raised_after_the_events_received(self):
        def pages(issue):
            yield "first"
            raise GithubException(502, {"message": "bad gateway"}, None)
        timeline = get_data._fetch_timeline(pages, None)
        seen = []
        with self.assertRaises(GithubException):
            for event in timeline:
                seen.append(event)
        self.assertEqual(seen, ["first"])

    def test_refused_graphql_falls_back_to_rest(self):
        """A token that GraphQL does not accept gives the same profiles, through GET /user/{id}. GitHub refuses either
        with an HTTP error or with HTTP 200, INSUFFICIENT_SCOPES and no data."""
        test = self

        def http_error():
            raise GithubException(403, {"message": "Resource not accessible by personal access token"}, None)

        def scope_error():
            return {}, {"data": None, "errors": [{"type": "INSUFFICIENT_SCOPES", "message": "missing scope"}]}

        for refusal in (http_error, scope_error):
            get_data._reset_profile_cache()
            self.posts.clear()
            self.rest.clear()

            class Requester:
                graphql_url = "https://api.github.com/graphql"

                def requestJsonAndCheck(self, verb, url, input=None, refusal=refusal):
                    test.posts.append(input["variables"]["ids"])
                    return refusal()

            class Client:
                requester = Requester()

                def get_user_by_id(self, user_id):
                    test.rest.append(user_id)
                    return SimpleNamespace(raw_data=dict(PROFILES[user_id]))

            client = Client()
            with patch.object(get_data, "_github_client", lambda token: client):
                get_data._register_accounts({"user": dict(ALICE, node_id="N1")},
                                            [SimpleNamespace(raw_data={"event": "commented", "actor": dict(BOB, node_id="N2")})])
                self.assertEqual(get_data._get_user_data(1, "token"), PROFILES[1], refusal.__name__)
                self.assertEqual(get_data._get_user_data(2, "token"), PROFILES[2], refusal.__name__)
            self.assertEqual(len(self.posts), 1, refusal.__name__)   # one GraphQL attempt for the batch, not one per account
            self.assertEqual(self.rest, [1, 2], refusal.__name__)


class ExtractorTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.db, self.summary = extract(self.folder)

    def attributes(self):
        return dict(((e, a), v) for e, a, v in rows(self.db, """
            select t.description || ' ' || e.description, a.description, v.attribute_value from main.event_attribute_values v
            join main.event_attributes a on a.id = v.event_attribute_id join main.events e on e.id = v.event_id
            join main.event_types t on t.id = e.event_type_id"""))

    def test_extended_event_attributes(self):
        values = self.attributes()
        self.assertEqual(values[("labeled labeled (#2)", "label")], "enhancement")
        self.assertEqual(values[("reviewed reviewed (#2)", "review_state")], "approved")
        self.assertEqual(values[("milestoned milestoned (#2)", "milestone")], "v1")
        self.assertEqual(values[("merged merged (#2)", "commit_id")], "fff")
        self.assertEqual(values[("closed closed (#3)", "state_reason")], "not_planned")

    def test_created_event_carries_no_current_state(self):
        # The issue payload holds the current milestone and state reason of #1. The created event must not.
        names = {a for (e, a) in self.attributes() if e.startswith("created")}
        self.assertEqual(names, {"author_association"})

    def test_commit_shared_by_two_pull_requests_is_one_object(self):
        commits = rows(self.db, """select o.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where t.description = 'commit'""")
        self.assertEqual(commits, [("sha:abc",)])
        linked = rows(self.db, """select count(distinct l.event_id) from main.event_to_object l join main.objects o
            on o.id = l.object_id where o.description = 'sha:abc'""")
        self.assertEqual(linked, [(2,)])

    def test_failed_timeline_skips_its_item_only(self):
        """A timeline whose fetch stopped with an error, here a response that broke off, skips its item when the item is
        mapped, and the extraction goes on."""
        def events(item):
            for e in item.timeline:
                if item.raw_data["number"] == 2 and e["event"] == "labeled":
                    raise requests.exceptions.ChunkedEncodingError("Connection broken")
                yield SimpleNamespace(raw_data=e)
        db, summary = extract(tempfile.mkdtemp(), issues=ISSUES[2:], events=events)
        self.assertEqual(list(summary["skipped"]), [2])
        items = {d for d, in rows(db, """select o.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where t.description in ('issue', 'pull_request')""")}
        self.assertEqual(items, {"#1"})

    def test_failed_addition_maps_its_item_without_it(self):
        """When adding what REST payloads lack fails for a batch, it is added item by item, and an item for which it
        still fails is mapped without it and listed."""
        calls = []

        def enrich(repo, batch):
            calls.append(sorted(data["number"] for data, _ in batch))
            if any(data["number"] == 2 for data, _ in batch):
                raise get_data.GraphQLError("GraphQL errors")
        db, summary = extract(tempfile.mkdtemp(), issues=ISSUES[2:], enrich=enrich)
        self.assertEqual(calls, [[1, 2], [2], [1]])
        self.assertEqual((summary["skipped"], summary["enrichment"]["items_without_additions"]), ({}, {2: "GraphQLError: GraphQL errors"}))
        items = {d for d, in rows(db, """select o.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where t.description in ('issue', 'pull_request')""")}
        self.assertEqual(items, {"#1", "#2"})

    def test_failed_issue_leaves_no_trace(self):
        items = {d for d, in rows(self.db, """select o.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where t.description in ('issue', 'pull_request')""")}
        self.assertEqual(items, {"#1", "#2", "#3"})
        self.assertEqual(rows(self.db, "select count(*) from main.events where description like '%#4%'"), [(0,)])
        users = {d for d, in rows(self.db, "select description from main.objects where description like 'user:%'")}
        self.assertNotIn("user:4", users)
        self.assertEqual(list(self.summary["skipped"]), [4])

    def test_issues_and_pull_requests_have_their_own_types(self):
        types = dict(rows(self.db, """select o.description, t.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where o.description like '#%'"""))
        self.assertEqual(types, {"#1": "pull_request", "#2": "pull_request", "#3": "issue"})
        titles = rows(self.db, """select o.description, v.attribute_value from main.object_attribute_values v
            join main.object_attributes a on a.id = v.object_attribute_id join main.object_types t on t.id = a.object_type_id
            join main.objects o on o.id = v.object_id where a.description = 'title' and t.description = 'pull_request'
            order by 1""")
        self.assertEqual(titles, [("#1", "issue 1"), ("#2", "issue 2")])

    def test_deleted_account_keeps_the_issue(self):
        self.assertEqual(rows(self.db, "select count(*) from main.events where description like '%(#3)%'"), [(4,)])
        login = rows(self.db, """select v.attribute_value from main.object_attribute_values v join main.objects o
            on o.id = v.object_id join main.object_attributes a on a.id = v.object_attribute_id
            where o.description = 'user:3' and a.description = 'login'""")
        self.assertEqual(login, [("gone",)])

    def test_cross_references_link_to_the_referencing_item(self):
        links = rows(self.db, """select t.description || ' ' || e.description, o.description from main.event_to_object l
            join main.relation_qualifiers q on q.id = l.qualifier_id and q.description = 'source'
            join main.events e on e.id = l.event_id join main.event_types t on t.id = e.event_type_id
            join main.objects o on o.id = l.object_id order by 1, 2""")
        self.assertEqual(sorted(d for _, d in links), ["#2", "external:other/repo#9", "external:other/repo#9", "external:owner/repo#99"])
        external = dict(rows(self.db, """select a.description, v.attribute_value from main.object_attribute_values v
            join main.object_attributes a on a.id = v.object_attribute_id join main.objects o on o.id = v.object_id
            where o.description = 'external:other/repo#9'"""))
        self.assertEqual(external["repository"], "other/repo")
        self.assertEqual(external["kind"], "pull_request")
        self.assertEqual(external["merged_at"], "2024-01-01T20:00:00Z")
        author = rows(self.db, """select u.description from main.object_to_object r join main.objects o on o.id = r.source_object_id
            join main.objects u on u.id = r.target_object_id join main.relation_qualifiers q on q.id = r.qualifier_id
            where o.description = 'external:other/repo#9' and q.description = 'created'""")
        self.assertEqual(author, [("user:2",)])
        referenced = rows(self.db, """select count(*) from main.object_to_object r join main.relation_qualifiers q
            on q.id = r.qualifier_id where q.description = 'referenced_by'""")
        self.assertEqual(referenced, [(4,)])

    def test_dismissed_review_keeps_its_submitted_state(self):
        db, _ = extract(tempfile.mkdtemp(), issues=[issue(5, "2024-06-01T00:00:00Z", [
            {"event": "reviewed", "id": 77, "submitted_at": "2024-06-01T01:00:00Z", "user": BOB, "state": "dismissed"},
            {"event": "reviewed", "id": 78, "submitted_at": "2024-06-01T02:00:00Z", "user": BOB, "state": "approved"},
            {"event": "review_dismissed", "created_at": "2024-06-02T00:00:00Z", "actor": ALICE,
             "dismissed_review": {"review_id": 77, "state": "changes_requested", "dismissal_message": "outdated"}},
            {"event": "closed", "created_at": "2024-06-03T00:00:00Z", "actor": ALICE}], pull_request={"url": "d"})])
        states = rows(db, """select v.attribute_value from main.event_attribute_values v join main.event_attributes a
            on a.id = v.event_attribute_id join main.events e on e.id = v.event_id where a.description = 'review_state'
            order by e.timestamp""")
        self.assertEqual(states, [("changes_requested",), ("approved",)])

    def test_a_team_and_a_user_with_the_same_id_stay_apart(self):
        team = {"id": 1, "name": "Reviewers", "slug": "reviewers", "html_url": "https://github.com/orgs/o/teams/reviewers", "privacy": "closed"}
        db, _ = extract(tempfile.mkdtemp(), issues=[issue(6, "2024-07-01T00:00:00Z", [
            {"event": "review_requested", "created_at": "2024-07-01T01:00:00Z", "actor": BOB, "requested_team": team},
            {"event": "review_requested", "created_at": "2024-07-01T02:00:00Z", "actor": BOB, "requested_reviewer": ALICE}],
            pull_request={"url": "t"})])
        linked = rows(db, """select q.description, o.description from main.event_to_object l join main.objects o on o.id = l.object_id
            join main.relation_qualifiers q on q.id = l.qualifier_id where q.description like 'requested_%' order by 1""")
        self.assertEqual(linked, [("requested_reviewer", "user:1"), ("requested_team", "team:1")])


class OCEL2ExportTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.db, _ = extract(folder)
        self.sqlite = os.path.join(folder, "log.sqlite")
        pystackt.export_to_ocel2(self.db, "main", "ocel2", self.sqlite)
        self.lite = sqlite3.connect(self.sqlite)

    def tearDown(self):
        self.lite.close()

    def test_attribute_columns_in_alphabetical_order(self):
        # a fixed column order, which does not depend on the order in which the attributes first appear
        for kind in ("event", "object"):
            for (suffix,) in self.lite.execute(f"select ocel_type_map from {kind}_map_type"):
                columns = [r[1] for r in self.lite.execute(f'pragma table_info("{kind}_{suffix}")')]
                attributes = columns[3:] if kind == "object" else columns[2:]
                self.assertEqual(attributes, sorted(attributes), f"{kind}_{suffix}")

    def test_one_initial_row_per_object(self):
        objects = self.lite.execute("select count(*) from object").fetchone()[0]
        initial = 0
        for (suffix,) in self.lite.execute("select ocel_type_map from object_map_type"):
            initial += self.lite.execute(f'select count(*) from "object_{suffix}" where ocel_changed_field is null').fetchone()[0]
        self.assertEqual(initial, objects)
        login = self.lite.execute("select login from object_user u join object o on o.ocel_id = u.ocel_id "
                                  "where u.ocel_changed_field is null and login = 'bob'").fetchall()
        self.assertEqual(login, [("bob",)])

    def test_keys_are_declared_and_resolve(self):
        pk = [r[1] for r in self.lite.execute("pragma table_info(event)") if r[5]]
        self.assertEqual(pk, ["ocel_id"])
        self.assertTrue(self.lite.execute("pragma foreign_key_list(event_object)").fetchall())
        self.assertEqual(self.lite.execute("pragma foreign_key_check").fetchall(), [])

    def test_event_type_names_are_kept(self):
        types = dict(self.lite.execute("select ocel_type, ocel_type_map from event_map_type"))
        self.assertEqual(types["cross-referenced"], "cross_referenced")
        self.assertTrue(self.lite.execute("select count(*) from event where ocel_type = 'cross-referenced'").fetchone()[0])



# Pull requests with branch updates, an issue renamed twice and referenced by a commit (newest first).
PUSH_ISSUES = [
    issue(12, "2024-05-10T00:00:00Z", [
        {"event": "closed", "created_at": "2024-05-11T00:00:00Z", "actor": ALICE}], pull_request={"url": "z"}),
    issue(11, "2024-05-05T00:00:00Z", [
        {"event": "closed", "created_at": "2024-05-06T00:00:00Z", "actor": BOB}], pull_request={"url": "f"}),
    issue(10, "2024-05-01T00:00:00Z", [
        commit("c1", "2024-04-30T23:00:00Z"),   # dated before the pull request was opened
        {"event": "head_ref_force_pushed", "created_at": "2024-05-02T00:00:30Z", "actor": ALICE},
        commit("c2", "2024-05-02T00:00:00Z"),
        {"event": "merged", "created_at": "2024-05-03T00:00:00Z", "actor": ALICE},
        {"event": "closed", "created_at": "2024-05-03T00:00:00Z", "actor": ALICE}], pull_request={"url": "p"}),
    issue(9, "2024-04-01T00:00:00Z", [
        {"event": "renamed", "created_at": "2024-04-02T00:00:00Z", "actor": ALICE, "rename": {"from": "old", "to": "mid"}},
        {"event": "renamed", "created_at": "2024-04-03T00:00:00Z", "actor": BOB, "rename": {"from": "mid", "to": "issue 9"}},
        {"event": "referenced", "created_at": "2024-05-01T00:00:05Z", "actor": ALICE, "commit_id": "c1"},
        {"event": "closed", "created_at": "2024-05-03T00:00:01Z", "actor": ALICE}]),
]
HEADS = {10: {"head_ref": "feat", "head_repo": "owner/repo", "created_at": "2024-05-01T00:00:00Z", "closed_at": "2024-05-03T00:00:00Z"},
         11: {"head_ref": "patch", "head_repo": "someone/repo", "created_at": "2024-05-05T00:00:00Z", "closed_at": "2024-05-06T00:00:00Z"},
         12: {"head_ref": "feat", "head_repo": "owner/repo", "created_at": "2024-05-10T00:00:00Z", "closed_at": "2024-05-11T00:00:00Z"}}
ACTIVITY = [   # deliberately not in time order
    {"id": 6, "timestamp": "2024-05-13T00:00:00Z", "activity_type": "push", "ref": "refs/heads/feat", "before": "c9", "after": "c10", "actor": ALICE},   # after #12 closed
    {"id": 1, "timestamp": "2024-04-30T23:30:00Z", "activity_type": "branch_creation", "ref": "refs/heads/feat", "before": "0000", "after": "c1", "actor": ALICE},
    {"id": 2, "timestamp": "2024-05-01T12:00:00Z", "activity_type": "push", "ref": "refs/heads/feat", "before": "c1", "after": "cx", "actor": ALICE},
    {"id": 3, "timestamp": "2024-05-02T00:00:20Z", "activity_type": "force_push", "ref": "refs/heads/feat", "before": "cx", "after": "c2", "actor": ALICE},
    {"id": 4, "timestamp": "2024-05-04T00:00:00Z", "activity_type": "push", "ref": "refs/heads/feat", "before": "c2", "after": "c3", "actor": BOB},   # before #12 opened
    {"id": 9, "timestamp": "2024-05-10T06:00:00Z", "activity_type": "push", "ref": "refs/heads/feat", "before": "c3", "after": "c2", "actor": BOB},   # #12 resets to c2
    {"id": 5, "timestamp": "2024-05-12T00:00:00Z", "activity_type": "branch_deletion", "ref": "refs/heads/feat", "before": "c3", "after": "0000", "actor": ALICE},
    {"id": 7, "timestamp": "2024-05-01T13:00:00Z", "activity_type": "push", "ref": "refs/heads/other", "before": "a", "after": "b", "actor": ALICE},
    {"id": 8, "timestamp": "2024-05-05T01:00:00Z", "activity_type": "push", "ref": "refs/heads/patch", "before": "a", "after": "b", "actor": BOB},   # #11's head is a fork
]


def push_extract(**options):
    with patch.object(extractor, "_get_repository_activity", lambda repo: [dict(r) for r in ACTIVITY]):
        return extract(tempfile.mkdtemp(), issues=PUSH_ISSUES, heads=HEADS, **options)[0]


def event_rows(db, event_type):
    """(description, timestamp, attributes, links) per event of a type, in time order."""
    events = rows(db, f"""select e.id, e.description, strftime(e.timestamp, '%Y-%m-%dT%H:%M:%SZ') from main.events e
        join main.event_types t on t.id = e.event_type_id where t.description = '{event_type}' order by e.timestamp, e.id""")
    out = []
    for eid, description, ts in events:
        attrs = dict(rows(db, f"""select a.description, v.attribute_value from main.event_attribute_values v
            join main.event_attributes a on a.id = v.event_attribute_id where v.event_id = {eid}"""))
        links = sorted(rows(db, f"""select q.description, o.description from main.event_to_object l
            join main.relation_qualifiers q on q.id = l.qualifier_id join main.objects o on o.id = l.object_id where l.event_id = {eid}"""))
        out.append((description, ts, attrs, links))
    return out


class PushRecordsTest(unittest.TestCase):
    def setUp(self):
        self.db = push_extract(push_records=True)

    def test_branch_updates_become_pushed_events_of_their_pull_request(self):
        pushed = [(d, ts, a.get("push_type"), a.get("before_sha"), a.get("after_sha")) for d, ts, a, _ in event_rows(self.db, "pushed")]
        self.assertEqual(pushed, [
            ("pushed (#10)", "2024-04-30T23:30:00Z", "branch_creation", "0000", "c1"),   # before opening: the branch's first push
            ("pushed (#10)", "2024-05-01T12:00:00Z", "push", "c1", "cx"),
            ("pushed (#12)", "2024-05-04T00:00:00Z", "push", "c2", "c3"),            # the reused branch, after #10 closed
            ("pushed (#12)", "2024-05-10T06:00:00Z", "push", "c3", "c2"),
        ])

    def test_force_push_is_not_counted_twice(self):
        forced = event_rows(self.db, "head_ref_force_pushed")
        self.assertEqual(len(forced), 1)
        self.assertEqual({k: forced[0][2].get(k) for k in ("before_sha", "after_sha")}, {"before_sha": "cx", "after_sha": "c2"})
        self.assertNotIn("force_push", [a.get("push_type") for _, _, a, _ in event_rows(self.db, "pushed")])

    def test_links_of_pushed_events(self):
        first = event_rows(self.db, "pushed")[0][3]
        self.assertIn(("head", "sha:c1"), first)            # the commit at the branch head after the update
        self.assertIn(("timeline_event", "#10"), first)
        self.assertIn(("actor", "user:1"), first)
        second = event_rows(self.db, "pushed")[1][3]
        self.assertNotIn("head", [q for q, _ in second])     # cx is not an extracted commit

    def test_forks_and_other_branches_get_nothing(self):
        described = {d for d, _, _, _ in event_rows(self.db, "pushed")}
        self.assertNotIn("pushed (#11)", described)
        self.assertEqual(len(event_rows(self.db, "pushed")), 4)

    def test_head_links_reach_commits_of_items_mapped_later(self):
        last = event_rows(self.db, "pushed")[-1]
        self.assertEqual(last[0], "pushed (#12)")          # #12 is mapped before #10, whose commit c2 it points to
        self.assertIn(("head", "sha:c2"), last[3])

    def test_referenced_event_links_its_commit(self):
        links = event_rows(self.db, "referenced")[0][3]
        self.assertIn(("commit", "sha:c1"), links)

    def test_title_history(self):
        values = rows(self.db, """select strftime(v.timestamp, '%Y-%m-%dT%H:%M:%SZ'), v.attribute_value from main.object_attribute_values v
            join main.object_attributes a on a.id = v.object_attribute_id join main.objects o on o.id = v.object_id
            where o.description = '#9' and a.description = 'title' order by v.timestamp""")
        self.assertEqual(values, [("2024-04-01T00:00:00Z", "old"), ("2024-04-02T00:00:00Z", "mid"), ("2024-04-03T00:00:00Z", "issue 9")])
        renamed = event_rows(self.db, "renamed")
        self.assertEqual([(a["title_from"], a["title_to"]) for _, _, a, _ in renamed], [("old", "mid"), ("mid", "issue 9")])

    def test_title_history_in_the_ocel_export(self):
        sqlite = os.path.join(os.path.dirname(self.db), "log.sqlite")
        pystackt.export_to_ocel2(self.db, "main", "ocel2", sqlite)
        with sqlite3.connect(sqlite) as lite:
            # change rows fill only the changed column, so select by the object's id, not by its number
            got = lite.execute("""select ocel_time, ocel_changed_field, title from object_issue where ocel_id =
                (select ocel_id from object_issue where number = 9) order by ocel_time""").fetchall()
        self.assertEqual([(f, t) for _, f, t in got], [(None, "old"), ("title", "mid"), ("title", "issue 9")])

    def test_push_records_are_off_by_default(self):
        def refuse(repo):
            raise AssertionError("activity requested although push_records is off")
        with patch.object(extractor, "_get_repository_activity", refuse):
            db, _ = extract(tempfile.mkdtemp(), issues=PUSH_ISSUES, heads=HEADS)
        self.assertEqual(event_rows(db, "pushed"), [])


class ActivityPaginationTest(unittest.TestCase):
    def test_follows_next_links_and_keeps_the_fields_it_needs(self):
        calls = []
        pages = {"https://api.github.com/repos/o/r/activity": ({"link": '<https://api.github.com/repositories/1/activity?after=X>; rel="next"'},
                                                            [{"id": 1, "timestamp": "t1", "activity_type": "push", "ref": "r", "before": "a",
                                                              "after": "b", "actor": ALICE, "node_id": "drop"}]),
                 "https://api.github.com/repositories/1/activity?after=X": ({}, [{"id": 2, "timestamp": "t2", "activity_type": "force_push"}])}

        class Requester:
            def requestJsonAndCheck(self, verb, url, parameters=None):
                calls.append((url, parameters))
                return pages[url]
        repo = SimpleNamespace(url="https://api.github.com/repos/o/r", _requester=Requester())
        records = get_data._get_repository_activity(repo)
        self.assertEqual([r["id"] for r in records], [1, 2])
        self.assertNotIn("node_id", records[0])
        self.assertEqual(calls[0][1], {"per_page": 100, "direction": "asc"})
        self.assertIsNone(calls[1][1])


def record(i, ts, kind="push", ref="refs/heads/b"):
    return {"id": i, "timestamp": ts, "activity_type": kind, "ref": ref, "before": f"x{i}", "after": f"y{i}", "actor": ALICE}


def head(opened, closed, ref="b", repo="owner/repo"):
    return {"head_ref": ref, "head_repo": repo, "created_at": opened, "closed_at": closed}


class AssignPushesTest(unittest.TestCase):
    def ids(self, heads, activity, changes=None):
        """The updates each pull request gets: from `_assign_pushes`, then `_while_open` with its timeline's closings
        and reopenings (`changes`, by default its one closing)."""
        assigned = mapper._assign_pushes(heads, activity, "owner/repo")
        changes = changes or {n: [(mapper._parse_time(h["closed_at"]), "closed")] if h["closed_at"] else [] for n, h in heads.items()}
        return {n: [r["id"] for r in mapper._while_open(rs, changes[n])] for n, rs in assigned.items()}

    def test_window_rules(self):
        activity = [record(1, "2024-01-01T00:00:00Z", ref="refs/heads/other"),   # the record starts here
                    record(2, "2024-01-05T00:00:00Z"),    # before #2 opened, and the branch's creation is not in the record
                    record(3, "2024-01-10T00:00:00Z"),    # #2 and #3 both open
                    record(4, "2024-01-12T00:00:00Z"),    # #2 closed, #3 open
                    record(5, "2024-01-20T00:00:00Z"),    # both closed, before #4 opened
                    record(6, "2024-01-25T00:00:00Z")]    # #4 open
        heads = {1: head("2023-12-31T00:00:00Z", "2024-01-11T00:00:00Z"),   # opened before the record: nothing
                 2: head("2024-01-08T00:00:00Z", "2024-01-11T00:00:00Z"),
                 3: head("2024-01-09T00:00:00Z", "2024-01-15T00:00:00Z"),
                 4: head("2024-01-22T00:00:00Z", "2024-01-30T00:00:00Z"),
                 5: head("2024-01-08T00:00:00Z", "2024-01-30T00:00:00Z", repo="fork/repo")}
        self.assertEqual(self.ids(heads, activity), {2: [3], 3: [3, 4], 4: [5, 6]})

    def test_a_recreated_branch_starts_anew(self):
        activity = [record(1, "2024-01-01T00:00:00Z"), record(2, "2024-01-03T00:00:00Z", "branch_deletion"),
                    record(3, "2024-01-04T00:00:00Z"),                       # nobody's: the branch is gone
                    record(4, "2024-01-06T00:00:00Z", "branch_creation"), record(5, "2024-01-07T00:00:00Z", "force_push"),
                    record(6, "2024-01-09T00:00:00Z"), record(7, "2024-01-10T00:00:00Z", "branch_deletion"),
                    record(8, "2024-01-11T00:00:00Z")]                       # after the deletion
        heads = {1: head("2024-01-02T00:00:00Z", "2024-01-03T00:00:00Z"),
                 2: head("2024-01-08T00:00:00Z", "2024-01-10T00:00:00Z")}
        self.assertEqual(self.ids(heads, activity), {1: [], 2: [4, 5, 6]})

    def test_a_reopened_pull_request_keeps_only_the_updates_made_while_open(self):
        # closed with its branch deleted, branch created again while closed, reopened, updated, closed for good
        activity = [record(1, "2024-01-01T00:00:00Z", "branch_creation"), record(2, "2024-01-02T00:00:00Z", "force_push"),
                    record(3, "2024-01-03T00:00:00Z", "branch_deletion"), record(4, "2024-01-04T00:00:00Z", "branch_creation"),
                    record(5, "2024-01-05T00:00:00Z", "force_push"), record(6, "2024-01-07T00:00:00Z")]   # after the last closing
        heads = {1: head("2024-01-01T00:00:01Z", "2024-01-06T00:00:00Z")}
        t = mapper._parse_time
        changes = {1: [(t("2024-01-03T00:00:00Z"), "closed"), (t("2024-01-04T12:00:00Z"), "reopened"), (t("2024-01-06T00:00:00Z"), "closed")]}
        self.assertEqual(self.ids(heads, activity, changes), {1: [1, 2, 5]})

    def test_an_update_at_the_closing_counts_as_made_while_open(self):
        t = mapper._parse_time
        records = [record(1, "2024-01-02T00:00:00Z"), record(2, "2024-01-03T00:00:00Z")]
        self.assertEqual([r["id"] for r in mapper._while_open(records, [(t("2024-01-02T00:00:00Z"), "closed")])], [1])

    def test_an_uncovered_pull_request_still_bounds_the_next_one(self):
        activity = [record(1, "2024-01-01T00:00:00Z", ref="refs/heads/other"), record(2, "2024-01-03T00:00:00Z"),   # #1's
                    record(3, "2024-01-04T12:00:00Z"),    # after #1 closed, before #2 opened: prepares #2
                    record(4, "2024-01-06T00:00:00Z")]
        heads = {1: head("2023-12-01T00:00:00Z", "2024-01-04T00:00:00Z"), 2: head("2024-01-05T00:00:00Z", "2024-01-09T00:00:00Z")}
        self.assertEqual(self.ids(heads, activity), {2: [3, 4]})

    def test_a_pull_request_merged_into_the_branch_updates_it(self):
        activity = [record(1, "2024-01-01T00:00:00Z", "branch_creation"), record(2, "2024-01-02T00:00:00Z", "pr_merge"),
                    record(3, "2024-01-02T00:00:00Z", "pr_merge", ref="refs/heads/develop")]
        self.assertEqual(self.ids({1: head("2024-01-01T00:00:01Z", "2024-01-03T00:00:00Z")}, activity), {1: [1, 2]})

    def test_no_activity(self):
        self.assertEqual(mapper._assign_pushes({1: head("2024-01-01T00:00:00Z", None)}, [], "owner/repo"), {})


class UnlistedIssuesTest(unittest.TestCase):
    def test_issues_the_listing_skips_are_requested_by_number(self):
        url = "https://api.github.com/repos/owner/repo"
        answers = {4: {"number": 4, "repository_url": url, "state": "closed"},
                   2: GithubException(404, {"message": "Not Found"}, None),       # deleted, or a discussion
                   1: RuntimeError("Github server redirected from https protocol to , please correct ...")}   # transferred

        class Lazy:
            def __init__(self, number):
                self.number = number

            @property
            def raw_data(self):
                answer = answers[self.number]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        requested = []

        def get_issue(number):
            requested.append(number)
            return Lazy(number)
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=get_issue,   # what a lazy client's repository holds
                               get_issues=lambda **kwargs: iter(()))           # no open issues listed
        listed = [SimpleNamespace(number=5), SimpleNamespace(number=3)]
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [5, 3, 4])
        self.assertEqual(requested, [4, 2, 1])
        requested.clear()
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, False, True, {})], [5, 3, 4])
        self.assertEqual(requested, [4])   # between 3 and 5 only
        answers[4] = dict(answers[4], state="open")
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [5, 3])     # closed issues only

    def test_open_issues_come_from_the_open_listing(self):
        url = "https://api.github.com/repos/owner/repo"
        requested, read = [], []

        def get_issue(number):
            requested.append(number)
            return SimpleNamespace(number=number, raw_data={"number": number, "repository_url": url, "state": "open"})

        def get_issues(**kwargs):
            self.assertEqual(kwargs, {"state": "open", "sort": "created", "direction": "desc"})
            for number in (12, 9, 7, 4, 2, 1):   # 12 is newer than the newest closed issue, 6 is missed
                read.append(number)
                yield SimpleNamespace(number=number)
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=get_issue, get_issues=get_issues)
        listed = [SimpleNamespace(number=n) for n in (10, 8, 5, 3)]
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, False, True, {})], [10, 8, 5, 3])
        self.assertEqual(requested, [6])        # 9, 7 and 4 are listed as open
        self.assertEqual(read, [12, 9, 7, 4, 2])   # down to the oldest number of the range, 3
        requested.clear()
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [10, 8, 5, 3])
        self.assertEqual(requested, [6])        # 2 and 1 are open too

        def failing(**kwargs):
            yield SimpleNamespace(number=9)
            raise GithubException(502, {"message": "Server Error"}, None)
        repo.get_issues = failing
        requested.clear()
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [10, 8, 5, 3])
        self.assertEqual(requested, [7, 6, 4, 2, 1])   # 9 was read before the failure, the others are requested

    def test_an_issue_listed_twice_is_yielded_once(self):
        # an issue opened while the listing is read moves the others down a page
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=None)
        listed = [SimpleNamespace(number=n) for n in (3, 2, 2, 1)]
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, False, {})], [3, 2, 1])

    def test_a_number_that_fails_is_listed_as_skipped(self):
        class Failing:
            number = 2

            @property
            def raw_data(self):
                raise GithubException(451, {"message": "Unavailable For Legal Reasons"}, None)
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=lambda number: Failing())
        skipped = {}
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, [SimpleNamespace(number=3), SimpleNamespace(number=1)],
                                                                    True, False, skipped)], [3, 1])
        self.assertEqual(list(skipped), [2])


def node_id(graphql_type, database_id):
    """An older-format node id: the base64 of "<length>:<type><id>"."""
    return base64.b64encode(f"0{len(graphql_type)}:{graphql_type}{database_id}".encode()).decode()


ALICE_REST = dict(ALICE, node_id="U_alice")
ALICE_GRAPHQL = {"__typename": "User", "login": "alice", "url": "https://github.com/alice", "databaseId": 1, "id": "U_alice"}
BOB_GRAPHQL = {"__typename": "User", "login": "bob", "url": "https://github.com/bob", "databaseId": 2, "id": "U_bob"}


class LongTimelineTest(unittest.TestCase):
    """Timelines completed past GitHub's limit of 310 listed issue events (`_complete_timeline`, `_timeline_nodes`)."""

    def setUp(self):
        get_data._reset_completion()

    def complete(self, rest, nodes, issue_events):
        """`_complete_timeline` on pull request #5 with the REST timeline `rest`, GraphQL's events `nodes` ({type: [nodes]})
        and the events that REST returns by id (`issue_events`, {database id: event})."""
        class Requester:
            def requestJsonAndCheck(self, verb, url, **kwargs):
                number = int(url.rsplit("/", 1)[1])
                if number not in issue_events:
                    raise UnknownObjectException(404, {"message": "Not Found"}, None)
                return {}, dict(issue_events[number], issue={"number": 5})
        item = SimpleNamespace(_rawData={"number": 5, "pull_request": {}}, url="https://api.github.com/repos/owner/repo/issues/5",
                               _requester=Requester())
        with patch.object(get_data, "_timeline_nodes", lambda *args: nodes):
            return [e.raw_data for e in get_data._complete_timeline(item, [SimpleNamespace(raw_data=e) for e in rest])]

    def test_node_ids(self):
        self.assertEqual(get_data._database_id("MDEyOkxhYmVsZWRFdmVudDkzMDAzOTk5Ng=="), 930039996)   # 012:LabeledEvent930039996
        self.assertEqual(get_data._database_id("IC_kwDOA3OuhM7nwYWt"), 3888219565)   # MessagePack [0, 57912964, 3888219565]
        with self.assertRaises(ValueError):
            get_data._database_id("X_kaFh")   # an array holding a string

    def test_missing_events_are_added_in_time_order(self):
        labeled, mentioned = node_id("LabeledEvent", 1), node_id("MentionedEvent", 2)
        rest = [{"event": "labeled", "id": 1, "node_id": labeled, "created_at": "2024-01-01T01:00:00Z", "actor": ALICE_REST,
                 "label": {"name": "old-name"}},
                {"event": "mentioned", "id": 2, "node_id": mentioned, "created_at": "2024-01-01T02:00:00Z", "actor": ALICE_REST},
                {"event": "commented", "id": 3, "node_id": "IC_3", "created_at": "2024-01-01T03:00:00Z", "actor": BOB}]
        nodes = {"LabeledEvent": [{"id": labeled, "createdAt": "2024-01-01T01:00:00Z"},
                                  {"id": node_id("LabeledEvent", 4), "createdAt": "2024-01-01T05:00:00Z"}],
                 "MentionedEvent": [{"id": mentioned, "createdAt": "2024-01-01T02:00:00Z", "actor": ALICE_GRAPHQL},
                                    {"id": node_id("MentionedEvent", 5), "createdAt": "2024-01-01T04:00:00Z", "actor": BOB_GRAPHQL}],
                 "MergedEvent": [{"id": node_id("MergedEvent", 6), "createdAt": "2024-01-01T06:00:00Z"}]}
        issue_events = {4: {"event": "labeled", "id": 4, "node_id": node_id("LabeledEvent", 4), "created_at": "2024-01-01T05:00:00Z",
                            "actor": ALICE_REST, "label": {"name": "old-name"}},   # the name at the time, which GraphQL lacks
                        6: {"event": "merged", "id": 6, "node_id": node_id("MergedEvent", 6), "created_at": "2024-01-01T06:00:00Z",
                            "actor": ALICE_REST, "commit_id": "fff"}}
        events = self.complete(rest, nodes, issue_events)
        self.assertEqual([(e["event"], e["created_at"][11:13], e.get("completed_from")) for e in events],
                         [("labeled", "01", None), ("mentioned", "02", None), ("commented", "03", None),
                          ("mentioned", "04", "graphql"), ("labeled", "05", "issue_event"), ("merged", "06", "issue_event")])
        self.assertEqual(events[3]["actor"], {"id": 2, "login": "bob", "html_url": "https://github.com/bob", "type": "User", "node_id": "U_bob"})
        self.assertEqual(events[4]["label"], {"name": "old-name"})
        self.assertNotIn("issue", events[5])
        self.assertEqual(get_data._completion["items_completed"], [5])
        self.assertEqual(dict(get_data._completion["events_added"]), {"mentioned": 1, "labeled": 1, "merged": 1})

    def test_mentions_are_requested_from_rest_when_graphql_differs(self):
        mentioned = node_id("MentionedEvent", 2)
        rest = [{"event": "mentioned", "id": 2, "node_id": mentioned, "created_at": "2024-01-01T02:00:00Z", "actor": None}]
        nodes = {"MentionedEvent": [{"id": mentioned, "createdAt": "2024-01-01T02:00:00Z", "actor": ALICE_GRAPHQL},
                                    {"id": node_id("MentionedEvent", 5), "createdAt": "2024-01-01T04:00:00Z", "actor": BOB_GRAPHQL},
                                    {"id": node_id("MentionedEvent", 7), "createdAt": "2024-01-01T05:00:00Z", "actor": BOB_GRAPHQL}]}
        issue_events = {5: {"event": "mentioned", "id": 5, "node_id": node_id("MentionedEvent", 5), "created_at": "2024-01-01T04:00:00Z",
                            "actor": dict(BOB, node_id="U_bob")}}   # REST no longer returns 7
        events = self.complete(rest, nodes, issue_events)
        self.assertEqual([(e["id"], e.get("completed_from")) for e in events], [(2, None), (5, "issue_event")])
        self.assertEqual(get_data._completion["events_unavailable"], {5: [node_id("MentionedEvent", 7)]})

    def test_events_that_only_rest_lists_are_reported(self):
        rest = [{"event": "added_to_project_v2", "id": 8, "node_id": "ATPV_8", "created_at": "2024-01-01T01:00:00Z", "actor": ALICE_REST}]
        self.assertEqual(self.complete(rest, {"LabeledEvent": []}, {}), rest)
        self.assertEqual(get_data._completion["listed_by_rest_only"], {5: {"added_to_project_v2": 1}})
        self.assertEqual(get_data._completion["items_completed"], [])

    def test_refused_types_are_left_out_and_pages_continue(self):
        types = [("LABELED_EVENT", "LabeledEvent"), ("ADDED_TO_PROJECT_V2_EVENT", "AddedToProjectV2Event"),
                 ("MENTIONED_EVENT", "MentionedEvent")]
        queries = []

        def graphql(requester, query, variables):
            queries.append(query)
            lines = query.split("\n")
            refused = [n for n, line in enumerate(lines, 1) if "ADDED_TO_PROJECT_V2_EVENT" in line]
            if refused:
                raise get_data._InsufficientScopes([{"type": "INSUFFICIENT_SCOPES", "message": "read:project",
                                                     "locations": [{"line": n, "column": 99}]} for n in refused])
            item = {}
            for line in lines:
                found = re.match(r"t(\d+): timelineItems.*itemTypes: \[(\w+)\]", line)
                if found:
                    first_page = variables[f"c{found.group(1)}"] is None
                    more = found.group(2) == "MENTIONED_EVENT" and first_page
                    item[f"t{found.group(1)}"] = {"pageInfo": {"hasNextPage": more, "endCursor": "next" if more else None},
                                                  "nodes": [{"id": f"{found.group(2)}-{'1' if first_page else '2'}"}]}
            return {"repository": {"pullRequest": item}}

        with patch.object(get_data, "_types_of", lambda requester, kind: types), patch.object(get_data, "_graphql", graphql):
            found = get_data._timeline_nodes(None, "PullRequest", "owner", "repo", 5)
        self.assertEqual(found, {"LabeledEvent": [{"id": "LABELED_EVENT-1"}],
                                 "MentionedEvent": [{"id": "MENTIONED_EVENT-1"}, {"id": "MENTIONED_EVENT-2"}]})
        self.assertEqual(get_data._completion["types_unavailable"], {"AddedToProjectV2Event"})
        self.assertEqual(len(queries), 3)   # refused, both types, then the second page of mentions only
        self.assertEqual(queries[2].count("timelineItems("), 1)

    def test_a_type_cut_short_goes_on_after_its_last_cursor(self):
        pages = []

        def graphql(requester, query, variables):
            pages.append(variables["c0"])
            nodes = [{"id": "L1"}, {"id": "L2"}] if variables["c0"] is None else [{"id": "L3"}] if variables["c0"] == "c2" else []
            return {"repository": {"issue": {"t0": {"totalCount": 4, "pageInfo": {"hasNextPage": False, "endCursor": f"c{len(nodes)}"},
                                                    "nodes": nodes}}}}
        with patch.object(get_data, "_types_of", lambda requester, kind: [("LABELED_EVENT", "LabeledEvent")]), \
             patch.object(get_data, "_graphql", graphql):
            found = get_data._timeline_nodes(None, "Issue", "owner", "repo", 5)
        self.assertEqual(found, {"LabeledEvent": [{"id": "L1"}, {"id": "L2"}, {"id": "L3"}]})
        self.assertEqual(pages, [None, "c2", "c1"])   # 3 of 4 events, and a last page without any

    def test_refusal_without_location_stops(self):
        def graphql(requester, query, variables):
            raise get_data._InsufficientScopes([{"type": "INSUFFICIENT_SCOPES", "message": "read:project"}])
        with patch.object(get_data, "_types_of", lambda requester, kind: [("LABELED_EVENT", "LabeledEvent")]), \
             patch.object(get_data, "_graphql", graphql), self.assertRaises(RuntimeError):
            get_data._timeline_nodes(None, "Issue", "owner", "repo", 5)

    def test_rate_limits_are_waited_out_without_using_attempts(self):
        reset = 1_700_000_000
        replies = [({"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)},
                    {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit already exceeded"}]}),
                   ({"retry-after": "30"}, {"message": "You have exceeded a secondary rate limit."})]
        replies += [({}, {"errors": [{"type": "RATE_LIMITED"}]})] * 4
        replies.append(({}, {"data": {"repository": {}}}))

        class Requester:
            graphql_url = "/graphql"
            def requestJsonAndCheck(self, verb, url, input=None):
                return replies.pop(0)
        waits = []
        with patch.object(get_data.time, "sleep", waits.append), patch.object(get_data.time, "time", lambda: reset - 100):
            self.assertEqual(get_data._graphql(Requester(), "query", {}), {"repository": {}})
        self.assertEqual(waits, [101, 30, 240, 480, 960, 1920])   # more waits than attempts, doubling without a time

        replies[:] = [({}, {"errors": [{"type": "RATE_LIMITED"}]})] * (get_data.RATE_LIMIT_WAITS + 1)
        with patch.object(get_data.time, "sleep", lambda seconds: None), self.assertRaises(RuntimeError):
            get_data._graphql(Requester(), "query", {})

    def test_short_timelines_are_not_completed(self):
        events = [SimpleNamespace(raw_data={"event": "labeled", "created_at": "2024-01-01T01:00:00Z"})] * (get_data.COMPLETE_FROM - 1)
        item = SimpleNamespace(get_timeline=lambda: events, _rawData={"number": 5, "state": "open"})
        with patch.object(get_data, "_complete_timeline", lambda *args: self.fail("completed a short timeline")):
            self.assertEqual(len(get_data._get_events(item)), get_data.COMPLETE_FROM - 1)


class ClosingTest(unittest.TestCase):
    """A closing that GitHub's timeline lacks, added from the item's closing time (`_with_closing`)."""

    def test_added_closing_is_stored_without_an_actor(self):
        item = issue(5, "2024-04-01T00:00:00Z", [], state="closed", closed_at="2024-04-02T00:00:00Z", state_reason="completed")
        events = lambda i: get_data._with_closing(i.raw_data, [SimpleNamespace(raw_data=e) for e in i.timeline])
        with tempfile.TemporaryDirectory() as folder:
            db, _ = extract(folder, issues=[item], events=events)
            closings = rows(db, """select e.timestamp, v.attribute_value, (select count(*) from main.event_to_object l
                join main.relation_qualifiers q on q.id = l.qualifier_id and q.description = 'actor' where l.event_id = e.id)
                from main.events e join main.event_types t on t.id = e.event_type_id and t.description = 'closed'
                left join main.event_attribute_values v on v.event_id = e.id
                left join main.event_attributes a on a.id = v.event_attribute_id where a.description = 'inferred_from'""")
        self.assertEqual([(str(t)[:19], v, n) for t, v, n in closings], [("2024-04-02 00:00:00", "closed_at", 0)])

    CLOSED = {"state": "closed", "closed_at": "2024-01-01T05:00:00Z", "state_reason": "duplicate"}

    def events(self, *raws):
        return [SimpleNamespace(raw_data=raw) for raw in raws]

    def test_closed_item_without_closing_gets_one(self):
        labeled = {"event": "labeled", "created_at": "2024-01-01T04:00:00Z"}
        later = {"event": "commented", "created_at": "2024-01-01T06:00:00Z"}
        events = [e.raw_data for e in get_data._with_closing(self.CLOSED, self.events(labeled, later))]
        self.assertEqual(events, [labeled, {"event": "closed", "created_at": "2024-01-01T05:00:00Z", "actor": None,
                                            "state_reason": "duplicate", "inferred_from": "closed_at"}, later])

    def test_closing_after_the_last_reopening_is_added(self):
        events = self.events({"event": "closed", "created_at": "2024-01-01T01:00:00Z"},
                             {"event": "reopened", "created_at": "2024-01-01T02:00:00Z"})
        self.assertEqual([e.raw_data["event"] for e in get_data._with_closing(self.CLOSED, events)], ["closed", "reopened", "closed"])

    def test_nothing_is_added_otherwise(self):
        closing = self.events({"event": "closed", "created_at": "2024-01-01T05:00:01Z"})   # a second after closed_at
        reopened_after_listing = self.events({"event": "reopened", "created_at": "2024-01-01T07:00:00Z"})
        for item, events in ((self.CLOSED, closing), (self.CLOSED, reopened_after_listing), ({"state": "open"}, [])):
            self.assertEqual(get_data._with_closing(item, events), events)


class CommentRecordTest(unittest.TestCase):
    def test_one_event_per_comment(self):
        grouped = {"event": "line-commented", "comments": [
            {"created_at": "2024-01-02T01:10:00Z", "user": BOB, "author_association": "MEMBER"},
            {"created_at": "2024-01-02T01:20:00Z", "user": ALICE, "author_association": "OWNER"}]}
        pr = issue(2, "2024-01-02T00:00:00Z", [grouped, {"event": "closed", "created_at": "2024-01-02T04:00:00Z", "actor": ALICE}],
                   pull_request={"url": "x"})
        pr.timeline = [e.raw_data for e in get_data._one_event_per_comment(SimpleNamespace(raw_data=e) for e in pr.timeline)]
        db, _ = extract(tempfile.mkdtemp(), issues=[pr])
        found = rows(db, """select cast(e.timestamp as varchar), o.description from main.events e
            join main.event_types t on t.id = e.event_type_id and t.description = 'line-commented'
            join main.event_to_object l on l.event_id = e.id join main.relation_qualifiers q on q.id = l.qualifier_id
            join main.objects o on o.id = l.object_id where q.description = 'actor' order by 1""")
        self.assertEqual(found, [("2024-01-02 01:10:00", "user:2"), ("2024-01-02 01:20:00", "user:1")])


class ReviewIdTest(unittest.TestCase):
    def test_dismissal_names_the_review(self):
        pr = issue(2, "2024-01-02T00:00:00Z", [
            {"event": "reviewed", "id": 77, "submitted_at": "2024-01-02T01:00:00Z", "user": BOB, "state": "approved"},
            {"event": "review_dismissed", "created_at": "2024-01-02T02:00:00Z", "actor": ALICE,
             "dismissed_review": {"review_id": 77, "state": "approved"}}], pull_request={"url": "x"})
        db, _ = extract(tempfile.mkdtemp(), issues=[pr])
        values = rows(db, """select t.description, v.attribute_value from main.event_attribute_values v
            join main.event_attributes a on a.id = v.event_attribute_id and a.description = 'review_id'
            join main.events e on e.id = v.event_id join main.event_types t on t.id = e.event_type_id order by 1""")
        self.assertEqual(values, [("review_dismissed", "77"), ("reviewed", "77")])


if __name__ == "__main__":
    unittest.main()


# ---------- what the review list and GraphQL add ------------------------------------------------------------------------

class CommandsTest(unittest.TestCase):
    def test_command_lines(self):
        text = ("/lgtm\r\nThanks!\n> /approve\n<!-- /hold\n/close -->\n /cc @x\n/usr/bin is a path\n/assign @alice @bob\n/LGTM\n"
                + "/" + "x" * 150)
        self.assertEqual(get_data._commands(text), ["/lgtm", "/assign @alice @bob", "/LGTM", "/" + "x" * 99])
        self.assertEqual(get_data._commands(None), [])


class FirstVersionTest(unittest.TestCase):
    def test_commands_come_from_the_text_as_first_written(self):
        item = {"number": 1, "node_id": "I1", "body": "/kind bug\n/lgtm"}
        unedited = {"event": "commented", "node_id": "C1", "body": "/hold", "created_at": "t", "updated_at": "t"}
        edited = {"event": "commented", "node_id": "C2", "body": "/approve", "created_at": "t", "updated_at": "u"}
        lost = {"event": "commented", "node_id": "C3", "body": "/close", "created_at": "t", "updated_at": "u"}
        reply = {"event": "reviewed", "node_id": "R1", "body": "", "submitted_at": "t"}   # from the review list: no text, no updated_at
        review = {"event": "reviewed", "node_id": "R2", "body": "/lgtm", "submitted_at": "t", "updated_at": "t"}
        answers = {"I1": {"lastEditedAt": "x", "includesCreatedEdit": True, "userContentEdits": {"nodes": [{"diff": "/kind bug"}]}},
                   "C2": {"lastEditedAt": "u", "includesCreatedEdit": True, "userContentEdits": {"nodes": [{"diff": "no command"}]}},
                   "C3": {"lastEditedAt": "u", "includesCreatedEdit": False, "userContentEdits": {"nodes": [{"diff": "/close"}]}}}
        asked = []

        def grouped(requester, parts, size, query):
            asked.extend(parts)
            for part in parts:
                yield part, answers.get(part)
        with patch.object(get_data, "_grouped", grouped):
            get_data._set_commands(None, [(item, [unedited, edited, lost, reply, review])])
        self.assertEqual(asked, ["I1", "C2", "C3"])
        self.assertEqual(item["commands"], ["/kind bug"])    # /lgtm was added by an edit
        self.assertEqual(unedited["commands"], ["/hold"])
        self.assertEqual(review["commands"], ["/lgtm"])
        self.assertNotIn("commands", edited)                 # added by an edit
        self.assertNotIn("commands", lost)                   # the history does not hold the first version
        self.assertNotIn("commands", reply)


def graphql_item(number, kind="Issue", repo="owner/repo"):
    return {"__typename": kind, "number": number, "url": f"https://github.com/{repo}/{'pull' if kind == 'PullRequest' else 'issues'}/{number}",
            "createdAt": "2024-01-01T00:00:00Z", "title": f"t{number}", "state": "MERGED" if kind == "PullRequest" else "OPEN",
            "closedAt": None, "repository": {"nameWithOwner": repo},
            "author": {"__typename": "User", "login": "alice", "url": "https://github.com/alice", "databaseId": 1, "id": "U1"},
            **({"mergedAt": "2024-01-02T00:00:00Z"} if kind == "PullRequest" else {})}


class DetailsTest(unittest.TestCase):
    REPO = "owner/repo"

    def details(self, event, node, number=5):
        return get_data._details(event, node, number, self.REPO)

    def test_board_status(self):
        node = {"project": {"number": 7, "title": "1.31 Enhancements Tracking", "url": "u"}, "wasAutomated": False,
                "previousStatus": "", "status": "Tracked"}
        self.assertEqual(self.details("project_v2_item_status_changed", node),
                         {"automated": False, "project": {"number": 7, "title": "1.31 Enhancements Tracking", "url": "u"}, "status_to": "Tracked"})

    def test_the_other_side_of_a_link(self):
        got = self.details("connected", {"subject": graphql_item(5), "source": graphql_item(9, "PullRequest")})
        self.assertEqual((got["qualifier"], got["target"]["number"], got["target"]["state"], got["target"]["pull_request"], got["target"]["user"]["id"]),
                         ("linked", 9, "closed", {"merged_at": "2024-01-02T00:00:00Z"}, 1))
        self.assertEqual(self.details("connected", {"subject": graphql_item(9, "PullRequest"), "source": graphql_item(5)})["target"]["number"], 9)

    def test_a_duplicate_points_to_the_original_and_the_original_to_the_duplicate(self):
        node = {"canonical": graphql_item(3), "duplicate": graphql_item(5)}
        side = lambda d: (d["qualifier"], d["target"]["number"])
        self.assertEqual(side(self.details("marked_as_duplicate", node, 5)), ("canonical", 3))
        self.assertEqual(side(self.details("marked_as_duplicate", node, 3)), ("duplicate", 5))

    def test_the_same_number_in_another_repository_is_another_item(self):
        node = {"subject": graphql_item(5), "source": graphql_item(5, repo="other/repo")}
        self.assertEqual(self.details("connected", node)["target"]["repository"], {"full_name": "other/repo"})

    def test_closer_issue_types_and_branches(self):
        self.assertEqual(self.details("closed", {"closer": graphql_item(9, "PullRequest"), "duplicateOf": None})["closer"]["number"], 9)
        self.assertEqual(self.details("closed", {"closer": {"__typename": "Commit"}, "duplicateOf": None}), {})
        self.assertEqual(self.details("issue_type_changed", {"issueType": {"name": "Bug"}, "prevIssueType": {"name": "Task"}}),
                         {"issue_type": "Bug", "issue_type_from": "Task"})
        self.assertEqual(self.details("automatic_base_change_succeeded", {"oldBase": "feat", "newBase": "main"}),
                         {"base_from": "feat", "base_to": "main"})

    def test_a_deleted_item_leaves_no_link(self):
        self.assertEqual(self.details("sub_issue_added", {"subIssue": None}), {})

    def test_events_are_matched_by_node_id_and_counted_when_missing(self):
        raws = [{"event": "connected", "node_id": "CE1"}, {"event": "labeled", "node_id": "LE1"},
                {"event": "sub_issue_added", "node_id": "SE1"}, {"event": "base_ref_changed", "node_id": "BE1"},   # an issue has no target branch
                {"event": "blocked_by_added", "node_id": "BB1"}]   # a type that this GraphQL schema lacks
        queries = []
        types = [("CONNECTED_EVENT", "ConnectedEvent"), ("SUB_ISSUE_ADDED_EVENT", "SubIssueAddedEvent")]

        def grouped(requester, parts, size, query):
            queries.append(query(parts))
            for part in parts:
                yield part, {"issueOrPullRequest": {"timelineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"__typename": "ConnectedEvent", "id": "CE1", "subject": graphql_item(5), "source": graphql_item(9, "PullRequest")}]}}}
        get_data._reset_enrichment()
        with patch.object(get_data, "_grouped", grouped), patch.object(get_data, "_types_of", lambda requester, kind: types):
            get_data._set_details(None, "owner", "repo", [({"number": 5}, raws)])
        self.assertIn("timelineItems(first: 2, itemTypes: [\nCONNECTED_EVENT,\nSUB_ISSUE_ADDED_EVENT\n])", queries[0])
        self.assertIn("... on Issue {", queries[0])
        self.assertEqual(raws[0]["details"]["target"]["number"], 9)
        self.assertNotIn("details", raws[2])
        self.assertEqual(dict(get_data._enrichment["events_without_details"]), {"sub_issue_added": 1, "blocked_by_added": 1})

    def test_a_timeline_cut_short_goes_on_after_its_last_cursor(self):
        page = lambda nodes, more=False: {"totalCount": 3, "pageInfo": {"hasNextPage": more, "endCursor": "c" if nodes else None},
                                          "nodes": nodes}
        self.assertEqual(get_data._next_cursor(page([{"id": "A"}], more=True), 1), "c")
        self.assertEqual(get_data._next_cursor(page([{"id": "A"}, {"id": "B"}]), 2), "c")   # 2 of 3 and no next page
        self.assertIsNone(get_data._next_cursor(page([]), 2))   # a page without events ends it
        self.assertIsNone(get_data._next_cursor(page([{"id": "A"}]), 3))

        raws = [{"event": "project_v2_item_status_changed", "node_id": f"S{i}"} for i in range(3)]
        queries = []

        def grouped(requester, parts, size, query):
            queries.append(query(parts))
            for part in parts:
                nodes = [{"__typename": "ProjectV2ItemStatusChangedEvent", "id": f"S{i}", "status": "Done"}
                         for i in ((0, 1) if part[4] is None else (2,))]
                yield part, {"issueOrPullRequest": {"timelineItems": page(nodes)}}
        get_data._reset_enrichment()
        types = [("PROJECT_V2_ITEM_STATUS_CHANGED_EVENT", "ProjectV2ItemStatusChangedEvent")]
        with patch.object(get_data, "_grouped", grouped), patch.object(get_data, "_types_of", lambda requester, kind: types):
            get_data._set_details(None, "owner", "repo", [({"number": 5}, raws)])
        self.assertIn("timelineItems(first: 3, itemTypes: [\nPROJECT_V2_ITEM_STATUS_CHANGED_EVENT\n]) { totalCount", queries[0])
        self.assertIn('timelineItems(first: 100, after: "c"', queries[1])
        self.assertEqual([raw["details"]["status_to"] for raw in raws], ["Done"] * 3)
        self.assertEqual(dict(get_data._enrichment["events_without_details"]), {})

    def test_failed_addition_leaves_payloads_and_counts_as_they_were(self):
        data, raws = {"number": 5, "pull_request": {"url": "p"}}, [{"event": "connected", "node_id": "CE1"}]

        def details(requester, owner, name, batch):
            raws[0]["details"] = {"target": {"number": 9}}
            get_data._enrichment["events_with_details"]["connected"] += 1

        def commands(requester, batch):
            data["commands"] = ["/lgtm"]
            raise get_data.GraphQLError("GraphQL errors")
        get_data._reset_enrichment()
        repo = SimpleNamespace(_requester=None, url="https://api.github.com/repos/owner/repo")
        with patch.object(get_data, "_set_details", details), patch.object(get_data, "_set_commands", commands), \
             self.assertRaises(RuntimeError):
            get_data._enrich_batch(repo, [(data, raws)])
        self.assertEqual((data, raws), ({"number": 5, "pull_request": {"url": "p"}}, [{"event": "connected", "node_id": "CE1"}]))
        self.assertEqual(dict(get_data._enrichment["events_with_details"]), {})


class GraphQLBatchTest(unittest.TestCase):
    def requester(self, body):
        return SimpleNamespace(graphql_url="g", requestJsonAndCheck=lambda *args, **kwargs: ({}, body))

    def test_a_group_too_large_is_asked_in_halves(self):
        sizes = []

        def graphql(requester, query, variables, attempts=5, missing_ok=False):
            parts = query.split()
            sizes.append(len(parts))
            if len(parts) > 2:
                raise get_data._TooLarge("Resource limits for this query exceeded.")
            return {f"p{i}": part for i, part in enumerate(parts)}
        with patch.object(get_data, "_graphql", graphql):
            got = list(get_data._grouped(None, list("abcde"), 4, lambda group: " ".join(group)))
        self.assertEqual(got, [(x, x) for x in "abcde"])
        self.assertEqual(sizes, [4, 2, 2, 1])

    def test_objects_not_found_or_not_shown_are_given_as_none(self):
        body = {"data": {"p0": None, "p1": {"x": 1}, "p2": None},
                "errors": [{"type": "NOT_FOUND", "path": ["p0"]}, {"type": "FORBIDDEN", "path": ["p2"]}]}
        self.assertEqual(get_data._graphql(self.requester(body), "q", {}, missing_ok=True), body["data"])

    def test_resource_limits_raise_at_once(self):
        body = {"data": {"p0": None}, "errors": [{"message": "Resource limits for this query exceeded."}]}
        with self.assertRaises(get_data._TooLarge):
            get_data._graphql(self.requester(body), "q", {}, missing_ok=True)


class ReviewListTest(unittest.TestCase):
    def test_reviews_only_the_list_has_are_added_in_time_order(self):
        timeline = [SimpleNamespace(raw_data={"event": "reviewed", "id": 1, "state": "approved", "submitted_at": "2024-01-01T10:00:00Z"}),
                    SimpleNamespace(raw_data={"event": "commented", "created_at": "2024-01-01T12:00:00Z"})]
        listed = [{"id": 1, "state": "APPROVED", "submitted_at": "2024-01-01T10:00:00Z"},
                  {"id": 2, "state": "COMMENTED", "submitted_at": "2024-01-01T11:00:00Z", "body": ""},
                  {"id": 3, "state": "PENDING", "submitted_at": None},
                  {"id": 4, "state": "DISMISSED", "submitted_at": "2024-01-01T13:00:00Z"}]
        calls = []

        def request(verb, url, parameters=None):
            calls.append(url)
            return {}, listed
        issue = SimpleNamespace(_rawData={"number": 7, "pull_request": {"url": "x"}}, url="https://api.github.com/repos/o/r/issues/7",
                                _requester=SimpleNamespace(requestJsonAndCheck=request))
        got = [event.raw_data for event in get_data._with_review_list(issue, timeline)]
        self.assertEqual([(e["event"], e.get("id"), e.get("state")) for e in got],
                         [("reviewed", 1, "approved"), ("reviewed", 2, "commented"), ("commented", None, None), ("reviewed", 4, "dismissed")])
        self.assertEqual(got[1]["completed_from"], "review_list")
        self.assertEqual(calls, ["/repos/o/r/pulls/7/reviews"])

    def test_an_issue_has_no_review_list(self):
        issue = SimpleNamespace(_rawData={"number": 8}, url="u", _requester=None)
        self.assertEqual(get_data._with_review_list(issue, []), [])


class PullHeadsTest(unittest.TestCase):
    def test_a_deleted_fork_is_still_a_fork(self):
        pulls = [SimpleNamespace(_rawData={"number": 1, "head": {"ref": "patch", "repo": None, "label": "someone:patch"},
                                           "base": {"ref": "main", "label": "owner:main"}, "created_at": "c", "closed_at": None}),
                 SimpleNamespace(_rawData={"number": 2, "head": {"ref": "feat", "repo": {"full_name": "owner/repo"}, "label": "owner:feat"},
                                           "base": {"ref": "develop", "label": "owner:develop"}, "created_at": "c", "closed_at": "d"})]
        heads = get_data._get_pull_heads(SimpleNamespace(get_pulls=lambda **kwargs: pulls))
        heads.read_down_to(0)
        self.assertEqual((heads[1]["from_fork"], heads[1]["head_repo"], heads[1]["base_ref"]), (True, None, "main"))
        self.assertEqual((heads[2]["from_fork"], heads[2]["head_ref"], heads[2]["base_ref"]), (False, "feat", "develop"))


EARLY = get_data._parse_time("2000-01-01T00:00:00Z")   # a merge before every release: every release is compared


class ReleasesTest(unittest.TestCase):
    def test_each_release_lists_what_it_adds_to_the_one_before(self):
        root = "https://api.github.com/repos/o/r"
        pages = {f"{root}/releases": [
                     {"id": 3, "tag_name": "v1.1.0", "published_at": "2024-02-01T00:00:00Z", "draft": False, "html_url": "h3"},
                     {"id": 9, "tag_name": "v2.0.0", "published_at": None, "draft": True},
                     {"id": 1, "tag_name": "v1.0.0", "published_at": "2024-01-01T00:00:00Z", "draft": False, "html_url": "h1"},
                     {"id": 4, "tag_name": "v1.0.1", "published_at": "2024-01-15T00:00:00Z", "draft": False, "html_url": "h4"}],
                 f"{root}/compare/v1.0.0...v1.0.1": {"commits": [{"sha": "fix"}]},
                 f"{root}/compare/v1.0.1...v1.1.0": None}   # refused: a tag deleted since

        def request(verb, url, parameters=None):
            if pages[url] is None:
                raise GithubException(404, {"message": "Not Found"}, None)
            return {}, pages[url]
        get_data._reset_enrichment()
        releases = get_data._get_releases(SimpleNamespace(url=root, _requester=SimpleNamespace(requestJsonAndCheck=request)), EARLY)
        self.assertEqual([(r["tag_name"], r["commits"]) for r in releases], [("v1.0.0", None), ("v1.0.1", ["fix"]), ("v1.1.0", None)])
        self.assertEqual(get_data._enrichment["releases_without_commits"], ["v1.0.0", "v1.1.0"])

    def test_a_prerelease_is_compared_with_the_release_before_and_a_full_release_with_the_full_release_before(self):
        listing = [{"id": i, "tag_name": tag, "published_at": f"2024-0{i + 1}-01T00:00:00Z", "draft": False, "prerelease": pre, "html_url": tag}
                   for i, (tag, pre) in enumerate([("v1.0.0-beta.1", True), ("v1.0.0", False), ("v1.1.0-rc.1", True),
                                                   ("v1.0.1", False), ("v1.1.0", False)])]
        asked = []

        def request(verb, url, parameters=None):
            if url.endswith("/releases"):
                return {}, listing
            asked.append(url.split("/compare/")[1])
            return {}, {"commits": [{"sha": url.split("...")[1]}]}
        get_data._reset_enrichment()
        releases = get_data._get_releases(SimpleNamespace(url="https://api.github.com/repos/o/r",
                                                          _requester=SimpleNamespace(requestJsonAndCheck=request)), EARLY)
        self.assertEqual(asked, ["v1.0.0-beta.1...v1.0.0", "v1.0.0...v1.1.0-rc.1", "v1.0.0...v1.0.1", "v1.0.1...v1.1.0"])
        self.assertEqual([r["prerelease"] for r in releases], [True, False, True, False, False])

    def test_pull_requests_with_the_same_merge_commit_are_each_released(self):
        """GitHub marks a pull request whose commits are already in the base as merged with the same commit as the one
        that brought them there."""
        def merged(number, time):
            return issue(number, "2024-06-01T00:00:00Z", [{"event": "merged", "created_at": time, "actor": ALICE, "commit_id": "m"},
                                                          {"event": "closed", "created_at": time, "actor": ALICE}], pull_request={"url": "p"})
        db, summary = extract(tempfile.mkdtemp(), issues=[merged(31, "2024-06-03T01:00:00Z"), merged(30, "2024-06-03T00:00:00Z")],
                              releases=[{"id": 1, "tag_name": "v1", "published_at": "2024-06-10T00:00:00Z", "html_url": "r", "prerelease": False,
                                         "commits": ["m"]}])
        self.assertEqual([d for d, _, _, _ in event_rows(db, "released")], ["released (#31)", "released (#30)"])
        self.assertEqual(summary["releases"]["released"], 2)


def item_payload(number, repo="owner/repo", pull=False):
    """An item that an event's details refer to, as get_data._rest_item gives it."""
    return {"html_url": f"https://github.com/{repo}/{'pull' if pull else 'issues'}/{number}", "number": number, "title": f"t{number}",
            "state": "open", "created_at": "2024-01-01T00:00:00Z", "closed_at": None, "repository": {"full_name": repo}, "user": ALICE,
            **({"pull_request": {"merged_at": None}} if pull else {})}


BOARD = {"number": 7, "title": "Board", "url": "https://github.com/orgs/o/projects/7"}
ENRICHED_ISSUES = [
    issue(22, "2024-06-05T00:00:00Z", [
        {"event": "merged", "created_at": "2024-06-12T00:00:00Z", "actor": ALICE, "commit_id": "m22"},   # after v1.1.0 was published
        {"event": "closed", "created_at": "2024-06-12T00:00:00Z", "actor": ALICE}], pull_request={"url": "p"},
        diff={"additions": 1, "deletions": 0, "changed_files": 1, "files": ["src/a.js"]}),   # mapped first, opened last
    issue(21, "2024-06-01T00:00:00Z", [
        {"event": "commented", "created_at": "2024-06-02T00:00:00Z", "actor": BOB, "commands": ["/lgtm", "/assign @alice"],
         "performed_via_github_app": {"slug": "some-app"}},
        {"event": "added_to_project_v2", "created_at": "2024-06-02T00:00:01Z", "actor": ALICE, "details": {"automated": False, "project": BOARD}},
        {"event": "base_ref_changed", "created_at": "2024-06-03T00:00:00Z", "actor": ALICE, "details": {"base_from": "develop", "base_to": "main"}},
        {"event": "merged", "created_at": "2024-06-04T00:00:00Z", "actor": ALICE, "commit_id": "m21"},
        {"event": "closed", "created_at": "2024-06-04T00:00:00Z", "actor": ALICE}],
        pull_request={"url": "p"}, commands=["/kind bug"],
        diff={"additions": 5, "deletions": 1, "changed_files": 2, "files": ["src/a.js", "CHANGELOG.md"]}),
    issue(20, "2024-05-01T00:00:00Z", [
        {"event": "added_to_project_v2", "created_at": "2024-05-02T00:00:00Z", "actor": ALICE, "details": {"automated": False, "project": BOARD}},
        {"event": "project_v2_item_status_changed", "created_at": "2024-05-03T00:00:00Z", "actor": ALICE,
         "details": {"automated": True, "project": BOARD, "status_to": "Done"}},
        {"event": "issue_type_changed", "created_at": "2024-05-04T00:00:00Z", "actor": ALICE, "details": {"issue_type": "Bug", "issue_type_from": "Task"}},
        {"event": "connected", "created_at": "2024-05-05T00:00:00Z", "actor": ALICE, "details": {"target": item_payload(21, pull=True), "qualifier": "linked"}},
        {"event": "sub_issue_added", "created_at": "2024-05-06T00:00:00Z", "actor": ALICE,
         "details": {"target": item_payload(5, "other/repo"), "qualifier": "sub_issue"}},
        {"event": "closed", "created_at": "2024-06-04T00:00:01Z", "actor": ALICE, "details": {"closer": item_payload(21, pull=True)}}]),
]
ENRICHED_HEADS = {21: {"head_ref": "21-fix", "head_repo": "owner/repo", "base_ref": "main", "from_fork": False,
                       "created_at": "2024-06-01T00:00:00Z", "closed_at": "2024-06-04T00:00:00Z"},
                  22: {"head_ref": "patch", "head_repo": None, "base_ref": "main", "from_fork": True,
                       "created_at": "2024-06-05T00:00:00Z", "closed_at": "2024-06-12T00:00:00Z"}}
RELEASES = [{"id": 1, "tag_name": "v1.0.0", "published_at": "2024-05-01T00:00:00Z", "html_url": "r1", "prerelease": False, "commits": None},
            {"id": 3, "tag_name": "v1.1.0-rc.1", "published_at": "2024-06-05T00:00:00Z", "html_url": "r3", "prerelease": True, "commits": ["m21"]},
            {"id": 2, "tag_name": "v1.1.0", "published_at": "2024-06-10T00:00:00Z", "html_url": "r2", "prerelease": False,
             "commits": ["m21", "m22", "other"]}]   # its comparison starts from v1.0.0, so it lists m21 again


class EnrichedExtractionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.summary = extract(tempfile.mkdtemp(), issues=ENRICHED_ISSUES, heads=ENRICHED_HEADS, releases=RELEASES)

    def test_commands_and_apps(self):
        (_, _, attributes, _), = event_rows(self.db, "commented")
        self.assertEqual((attributes["commands"], attributes["via_app"]), ("/lgtm\n/assign @alice", "some-app"))
        created = {d: a for d, _, a, _ in event_rows(self.db, "created")}
        self.assertEqual(created["create #21"].get("commands"), "/kind bug")
        self.assertNotIn("commands", created["create #20"])

    def test_boards_and_issue_types(self):
        added = event_rows(self.db, "added_to_project_v2")[0]
        status, = event_rows(self.db, "project_v2_item_status_changed")
        self.assertEqual((added[2]["automated"], status[2]["automated"], status[2]["status_to"]), ("false", "true", "Done"))
        self.assertIn(("project", f"project:{BOARD['url']}"), status[3])
        typed, = event_rows(self.db, "issue_type_changed")
        self.assertIn(("issue_type", "issue_type:Bug"), typed[3])
        self.assertIn(("previous_issue_type", "issue_type:Task"), typed[3])
        titles = rows(self.db, """select v.attribute_value from main.object_attribute_values v join main.object_attributes a
            on a.id = v.object_attribute_id join main.objects o on o.id = v.object_id where o.description like 'project:%' and a.description = 'title'""")
        self.assertEqual(titles, [("Board",)])

    def test_links_to_other_items(self):
        self.assertIn(("linked", "#21"), event_rows(self.db, "connected")[0][3])
        self.assertIn(("sub_issue", "external:other/repo#5"), event_rows(self.db, "sub_issue_added")[0][3])
        closings = {d: links for d, _, _, links in event_rows(self.db, "closed")}
        self.assertIn(("closer", "#21"), closings["closed (#20)"])

    def test_branches_and_diff_of_a_pull_request(self):
        values = rows(self.db, """select a.description, strftime(v.timestamp, '%Y-%m-%dT%H:%M:%SZ'), v.attribute_value
            from main.object_attribute_values v join main.object_attributes a on a.id = v.object_attribute_id
            join main.objects o on o.id = v.object_id where o.description = '#21' and a.description not in ('number', 'title', 'timeline_url')
            order by a.description, v.timestamp""")
        self.assertEqual(values, [("additions", "2024-06-01T00:00:00Z", "5"), ("base_branch", "2024-06-01T00:00:00Z", "develop"),
                                  ("base_branch", "2024-06-03T00:00:00Z", "main"), ("changed_files", "2024-06-01T00:00:00Z", "2"),
                                  ("deletions", "2024-06-01T00:00:00Z", "1"), ("from_fork", "2024-06-01T00:00:00Z", "false"),
                                  ("head_branch", "2024-06-01T00:00:00Z", "21-fix")])
        files = rows(self.db, """select t.description from main.object_to_object l join main.objects s on s.id = l.source_object_id
            join main.objects t on t.id = l.target_object_id join main.relation_qualifiers q on q.id = l.qualifier_id
            where s.description = '#21' and q.description = 'changed' order by t.description""")
        self.assertEqual(files, [("file:CHANGELOG.md",), ("file:src/a.js",)])
        base, = event_rows(self.db, "base_ref_changed")
        self.assertEqual((base[2]["base_from"], base[2]["base_to"]), ("develop", "main"))

    def test_objects_are_timed_at_their_first_use(self):
        # items are mapped newest first: #22 changes src/a.js and #21 adds to the board before the older items do
        times = dict(rows(self.db, f"""select o.description, strftime(min(v.timestamp), '%Y-%m-%dT%H:%M:%SZ') from main.objects o
            join main.object_attribute_values v on v.object_id = o.id where o.description in ('project:{BOARD['url']}', 'file:src/a.js')
            group by 1"""))
        self.assertEqual(times, {f"project:{BOARD['url']}": "2024-05-02T00:00:00Z", "file:src/a.js": "2024-06-01T00:00:00Z"})

    def test_a_merge_gets_its_first_prerelease_and_its_first_full_release(self):
        released = event_rows(self.db, "released") + event_rows(self.db, "prereleased")
        self.assertEqual([(d, ts, sorted(links)) for d, ts, _, links in released],
                         [("released (#21)", "2024-06-10T00:00:00Z", [("release", "release:v1.1.0"), ("timeline_event", "#21")]),
                          ("prereleased (#21)", "2024-06-05T00:00:00Z", [("release", "release:v1.1.0-rc.1"), ("timeline_event", "#21")])])
        self.assertEqual(self.summary["releases"], {"released": 1, "prereleased": 1, "published_before_the_merge": 1, "published": 3})
        flags = dict(rows(self.db, """select o.description, v.attribute_value from main.object_attribute_values v join main.object_attributes a
            on a.id = v.object_attribute_id join main.objects o on o.id = v.object_id where a.description = 'prerelease'"""))
        self.assertEqual(flags, {"release:v1.1.0": "false", "release:v1.1.0-rc.1": "true"})

    def test_ocel_export(self):
        sqlite = os.path.join(os.path.dirname(self.db), "log.sqlite")
        pystackt.export_to_ocel2(self.db, "main", "ocel2", sqlite)
        with sqlite3.connect(sqlite) as lite:
            types = {t for t, in lite.execute("select ocel_type from object_map_type")}
            commands = lite.execute("select commands from event_commented").fetchall()
        self.assertTrue({"project", "issue_type", "release", "file"} <= types)
        self.assertEqual(commands, [("/lgtm\n/assign @alice",)])


class RepositoryNameTest(unittest.TestCase):
    """The repository's full name as GitHub gives it decides which references stay within the repository: the name an
    extraction is asked for may differ in case, or be the former name of a renamed repository, which GitHub redirects."""

    def test_case_and_former_names(self):
        for given in ("Owner/Repo", "someone/old-name"):
            db, _ = extract(tempfile.mkdtemp(), given=given)
            external = {d for d, in rows(db, "select description from main.objects where description like 'external:%'")}
            self.assertEqual(external, {"external:other/repo#9", "external:owner/repo#99"}, given)

    def test_the_repository_is_fetched_when_connecting(self):
        """A lazy repository holds the name given until it is fetched. PyGithub follows the redirect from a former name
        without the query string, so the listings must use the address that the fetch gives."""
        class LazyRepository:
            full_name, url = "someone/old-name", "/repos/someone/old-name"

            def complete(self):
                self.full_name, self.url = "owner/repo", "https://api.github.com/repos/owner/repo"
                return self
        client = SimpleNamespace(get_repo=lambda name: LazyRepository())
        with patch.object(get_data, "_github_client", lambda token: client):
            repo = get_data._connect_to_github_repo("token", "someone", "old-name")
        self.assertEqual((repo.full_name, repo.url), ("owner/repo", "https://api.github.com/repos/owner/repo"))

    def test_case_of_a_head_repository(self):
        activity = [record(1, "2024-01-01T00:00:00Z"), record(2, "2024-01-03T00:00:00Z")]
        same = mapper._assign_pushes({1: head("2024-01-02T00:00:00Z", None)}, activity, "owner/repo")
        self.assertTrue(same[1])
        self.assertEqual(mapper._assign_pushes({1: head("2024-01-02T00:00:00Z", None, repo="Owner/Repo")}, activity, "owner/repo"), same)


class EagerClientTest(unittest.TestCase):
    def test_a_number_that_an_eager_client_cannot_get_is_passed_over(self):
        """PyGithub before 2.9 sends the request when `get_issue` is called, not when `raw_data` is read."""
        def get_issue(number):
            raise GithubException(404, {"message": "Not Found"}, None)
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=get_issue)
        skipped = {}
        listed = [SimpleNamespace(number=3), SimpleNamespace(number=1)]
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, False, skipped)], [3, 1])
        self.assertEqual(skipped, {})


def failing(error):
    def step(*args):
        raise error
    return step


class OptionalAdditionTest(unittest.TestCase):
    """An addition to a REST timeline that fails leaves the timeline as GitHub lists it, and the item is mapped."""

    def setUp(self):
        get_data._reset_completion()
        get_data._reset_enrichment()
        self.listed = [{"event": "labeled", "created_at": "2024-01-01T00:00:00Z"}]
        self.item = SimpleNamespace(_rawData={"number": 7, "state": "open", "pull_request": {"url": "p"}},
                                    get_timeline=lambda: [SimpleNamespace(raw_data=dict(e)) for e in self.listed])

    def test_a_failed_addition_is_listed(self):
        with patch.object(get_data, "COMPLETE_FROM", 1), \
             patch.object(get_data, "_complete_timeline", failing(get_data.GraphQLError("GraphQL errors"))), \
             patch.object(get_data, "_with_review_list", failing(GithubException(403, {"message": "Forbidden"}, None))):
            got = [event.raw_data for event in get_data._get_events(self.item)]
        self.assertEqual(got, self.listed)
        self.assertEqual(get_data._completion["items_not_completed"], {7: "GraphQLError: GraphQL errors"})
        self.assertEqual(list(get_data._enrichment["review_lists_unavailable"]), [7])

    def test_a_fault_in_the_code_is_raised(self):
        with patch.object(get_data, "_with_review_list", failing(KeyError("x"))), self.assertRaises(KeyError):
            get_data._get_events(self.item)


class EnrichmentFallbackTest(unittest.TestCase):
    """What `_enrich_fetched` does when adding what REST payloads lack fails for a batch."""

    def run_with(self, failures, graphql_answers=True):
        items = [issue(n, f"2024-01-0{n}T00:00:00Z", [{"event": "closed", "created_at": f"2024-01-0{n}T01:00:00Z", "actor": ALICE}])
                 for n in (3, 2, 1)]
        calls = []

        def enrich(repo, batch):
            numbers = [data["number"] for data, _ in batch]
            calls.append(numbers)
            error = failures.get("batch" if len(numbers) > 1 else numbers[0])
            if error is not None:
                raise error
        with patch.object(extractor, "_graphql_answers", lambda repo: graphql_answers):
            _, summary = extract(tempfile.mkdtemp(), issues=items, enrich=enrich)
        return calls, summary

    def test_an_outage_ends_the_attempts_of_the_batch(self):
        outage = requests.exceptions.RetryError("too many 502 error responses")
        calls, summary = self.run_with({"batch": outage, 3: outage}, graphql_answers=False)
        self.assertEqual(calls, [[3, 2, 1], [3]])
        self.assertEqual(sorted(summary["enrichment"]["items_without_additions"]), [1, 2, 3])
        self.assertEqual(summary["skipped"], {})

    def test_one_item_that_cannot_be_answered_leaves_the_others(self):
        outage = requests.exceptions.RetryError("too many 502 error responses")
        calls, summary = self.run_with({"batch": outage, 3: outage}, graphql_answers=True)
        self.assertEqual(calls, [[3, 2, 1], [3], [2], [1]])
        self.assertEqual(list(summary["enrichment"]["items_without_additions"]), [3])

    def test_a_fault_in_the_code_skips_its_item(self):
        for fault in (KeyError("bug"), RecursionError("bug")):   # Python's own RuntimeErrors are faults too
            calls, summary = self.run_with({"batch": fault, 2: fault})
            self.assertEqual(calls, [[3, 2, 1], [3], [2], [1]])
            self.assertEqual((list(summary["skipped"]), summary["enrichment"]["items_without_additions"]), ([2], {}))

    def test_graphql_answers(self):
        repo = SimpleNamespace(_requester=None)
        with patch.object(extractor, "_graphql", lambda *args, **kwargs: {"rateLimit": {}}):
            self.assertTrue(extractor._graphql_answers(repo))
        with patch.object(extractor, "_graphql", failing(requests.exceptions.ConnectionError("down"))):
            self.assertFalse(extractor._graphql_answers(repo))


class AfterTheLastItemTest(unittest.TestCase):
    """A request that fails after the last item leaves out only what it was for, and the log is stored in any case."""

    def test_a_failed_lookup_leaves_out_its_link_only(self):
        item = issue(8, "2024-02-01T00:00:00Z", [
            {"event": "cross-referenced", "created_at": "2024-02-01T01:00:00Z", "actor": ALICE,
             "source": {"issue": {"html_url": "https://github.com/owner/repo/issues/77", "number": 77, "user": BROKEN,
                                  "repository": {"full_name": "owner/repo"}}}},   # not extracted, its author's lookup fails
            {"event": "closed", "created_at": "2024-02-01T02:00:00Z", "actor": ALICE}])
        out = io.StringIO()
        with redirect_stdout(out):
            db, summary = extract(tempfile.mkdtemp(), issues=[item])
        (key, message), = summary["links_unresolved"].items()
        self.assertEqual((key.split()[1], message.split(":")[0]), ("source", "GithubException"))
        self.assertEqual(rows(db, "select count(*) from main.objects where description like 'external:%' or description = 'user:4'"), [(0,)])
        self.assertEqual(rows(db, "select count(*) from main.events where description like '%(#8)%'"), [(2,)])
        self.assertIn("WARNING: Links to items not made: 1", out.getvalue())

    def test_a_failed_release_listing_leaves_out_the_releases_only(self):
        out = io.StringIO()
        with redirect_stdout(out):
            db, summary = extract(tempfile.mkdtemp(), issues=ENRICHED_ISSUES, heads=ENRICHED_HEADS,
                                  releases=failing(GithubException(403, {"message": "Resource not accessible by personal access token"}, None)))
        self.assertTrue(summary["enrichment"]["releases_unavailable"].startswith("GithubException: 403"))
        self.assertEqual(summary["releases"], {"released": 0, "prereleased": 0, "published_before_the_merge": 0, "published": 0})
        self.assertEqual((event_rows(db, "released"), len(event_rows(db, "merged"))), ([], 2))
        self.assertIn("WARNING: No released or prereleased events", out.getvalue())

    def test_a_failed_pull_request_listing_leaves_out_the_branches_only(self):
        heads = FakeHeads()
        heads.error = "GithubException: 403 Resource not accessible by personal access token"
        db, summary = extract(tempfile.mkdtemp(), issues=ENRICHED_ISSUES, heads=heads, releases=RELEASES)
        self.assertEqual(summary["enrichment"]["branches_unavailable"], heads.error)
        self.assertEqual(rows(db, """select count(*) from main.object_attribute_values v join main.object_attributes a
            on a.id = v.object_attribute_id where a.description = 'head_branch'"""), [(0,)])
        self.assertEqual(len(event_rows(db, "released")), 1)

    def test_a_fault_after_the_loop_still_stores_the_log(self):
        folder = tempfile.mkdtemp()
        with patch.object(extractor, "_time_at_first_use", failing(ValueError("bug"))), self.assertRaises(ValueError):
            extract(folder)
        self.assertEqual(rows(os.path.join(folder, "log.duckdb"), "select count(*) > 0 from main.events"), [(True,)])

    def test_a_repository_without_items(self):
        self.assertEqual(get_data._get_issues(SimpleNamespace(get_issues=lambda **kwargs: []), None)[1], 0)
        db, summary = extract(tempfile.mkdtemp(), issues=[])
        self.assertEqual((summary["skipped"], rows(db, "select count(*) from main.events")), ({}, [(0,)]))


class PullHeadsReadingTest(unittest.TestCase):
    def listing(self, numbers, error=None):
        self.read = []

        def pulls():
            for n in numbers:
                self.read.append(n)
                yield SimpleNamespace(_rawData={"number": n, "head": {}, "base": {}, "created_at": "c", "closed_at": None})
            if error is not None:
                raise error
        return get_data._get_pull_heads(SimpleNamespace(get_pulls=lambda **kwargs: pulls()))

    def test_the_listing_is_read_only_as_far_as_asked(self):
        heads = self.listing(range(9, 0, -1))
        self.assertEqual(self.read, [])
        heads.read_down_to(7)
        self.assertEqual(self.read, [9, 8, 7])
        heads.read_down_to(8)
        self.assertEqual(self.read, [9, 8, 7])
        heads.read_down_to(0)
        self.assertEqual((sorted(heads), heads.error), (list(range(1, 10)), None))

    def test_a_failed_listing_keeps_what_it_gave(self):
        heads = self.listing([5], GithubException(403, {"message": "Resource not accessible by personal access token"}, None))
        heads.read_down_to(0)
        heads.read_down_to(0)
        self.assertEqual((list(heads), self.read), ([5], [5]))
        self.assertTrue(heads.error.startswith("GithubException: 403"))

    def test_any_failure_of_the_listing_is_named(self):
        """A listing that raised gives nothing more, so the pull requests after it get no branches, which `error` tells."""
        heads = self.listing([5, 4], RuntimeError("Github server redirected from https protocol to , please correct ..."))
        heads.read_down_to(0)
        heads.read_down_to(0)
        self.assertEqual(sorted(heads), [4, 5])
        self.assertTrue(heads.error.startswith("RuntimeError: Github server redirected"))


def listed_release(i, tag, published, prerelease=False):
    return {"id": i, "tag_name": tag, "published_at": published, "draft": False, "prerelease": prerelease, "html_url": tag}


class ReleaseCutOffTest(unittest.TestCase):
    def test_releases_before_the_earliest_merge_are_not_compared(self):
        listing = [listed_release(1, "v1", "2024-01-01T00:00:00Z"), listed_release(2, "v2", "2024-02-01T00:00:00Z"),
                   listed_release(3, "v3", "2024-03-01T00:00:00Z")]
        asked = []

        def request(verb, url, parameters=None):
            if url.endswith("/releases"):
                return {}, listing
            asked.append(url.split("/compare/")[1])
            return {}, {"commits": [{"sha": url.split("...")[1]}]}
        repo = SimpleNamespace(url="https://api.github.com/repos/o/r", _requester=SimpleNamespace(requestJsonAndCheck=request))
        get_data._reset_enrichment()
        releases = get_data._get_releases(repo, get_data._parse_time("2024-01-15T00:00:00Z"))
        self.assertEqual(asked, ["v1...v2", "v2...v3"])
        self.assertEqual([r["commits"] for r in releases], [None, ["v2"], ["v3"]])
        self.assertEqual(get_data._enrichment["releases_without_commits"], [])
        asked.clear()
        self.assertEqual([r["commits"] for r in get_data._get_releases(repo, None)], [None, None, None])   # no merge
        self.assertEqual(asked, [])

    def test_a_comparison_cut_at_10000_commits_is_listed(self):
        listing = [listed_release(1, "v1", "2024-01-01T00:00:00Z"), listed_release(2, "v2", "2024-02-01T00:00:00Z"),
                   listed_release(3, "v3", "2024-03-01T00:00:00Z")]

        def request(verb, url, parameters=None):
            if url.endswith("/releases"):
                return {}, listing
            if "/v1...v2" in url:   # two pages, the newest 3 of 5 commits
                if parameters:
                    return {"link": '<https://api.github.com/repos/o/r/compare/v1...v2?page=2>; rel="next"'}, {"ahead_by": 5, "commits": [{"sha": "c"}, {"sha": "d"}]}
                return {}, {"ahead_by": 5, "commits": [{"sha": "e"}]}
            return {}, {"ahead_by": 1, "commits": [{"sha": "f"}]}
        repo = SimpleNamespace(url="https://api.github.com/repos/o/r", _requester=SimpleNamespace(requestJsonAndCheck=request))
        get_data._reset_enrichment()
        releases = get_data._get_releases(repo, get_data._parse_time("2024-01-15T00:00:00Z"))
        self.assertEqual([r["commits"] for r in releases], [None, ["c", "d", "e"], ["f"]])
        self.assertEqual(get_data._enrichment["releases_capped"], {"v2": "3 of 5 commits listed"})

        def failing_later(verb, url, parameters=None):   # the releases are then unavailable, and none is listed as cut
            if "/v2...v3" in url:
                raise GithubException(502, {"message": "Server Error"}, None)
            return request(verb, url, parameters)
        repo._requester.requestJsonAndCheck = failing_later
        get_data._reset_enrichment()
        with self.assertRaises(GithubException):
            get_data._get_releases(repo, get_data._parse_time("2024-01-15T00:00:00Z"))
        self.assertEqual((get_data._enrichment["releases_capped"], get_data._enrichment["releases_without_commits"]), ({}, []))

    def test_a_release_published_before_the_merge_is_passed_over(self):
        """A full release published before the merge lists its commit (its tag moved later): the merge gets the first
        release and the first full release published after it."""
        merged = issue(30, "2024-06-01T00:00:00Z", [{"event": "merged", "created_at": "2024-06-03T00:00:00Z", "actor": ALICE, "commit_id": "m"},
                                                    {"event": "closed", "created_at": "2024-06-03T00:00:00Z", "actor": ALICE}],
                       pull_request={"url": "p"})
        releases = [dict(listed_release(1, "v1", "2024-06-01T00:00:00Z"), commits=["m"]),
                    dict(listed_release(2, "v2-rc", "2024-06-05T00:00:00Z", True), commits=["m"]),
                    dict(listed_release(3, "v2", "2024-06-10T00:00:00Z"), commits=["m"])]
        db, summary = extract(tempfile.mkdtemp(), issues=[merged], releases=releases)
        got = [(d, ts, [o for q, o in links if q == "release"]) for d, ts, _, links in event_rows(db, "prereleased") + event_rows(db, "released")]
        self.assertEqual(got, [("prereleased (#30)", "2024-06-05T00:00:00Z", ["release:v2-rc"]),
                               ("released (#30)", "2024-06-10T00:00:00Z", ["release:v2"])])
        self.assertEqual(summary["releases"], {"released": 1, "prereleased": 1, "published_before_the_merge": 1, "published": 3})


class ProfileOutageTest(unittest.TestCase):
    def lookups(self, error):
        posts = []

        class Requester:
            graphql_url = "https://api.github.com/graphql"

            def requestJsonAndCheck(self, verb, url, input=None):
                posts.append(len(input["variables"]["ids"]))
                raise error

        class Client:
            requester = Requester()

            def get_user_by_id(self, user_id):
                return SimpleNamespace(raw_data={"id": user_id})
        get_data._reset_profile_cache()
        accounts = [SimpleNamespace(raw_data={"event": "commented", "actor": {"id": i, "node_id": f"N{i}", "type": "User"}})
                    for i in range(1, 151)]
        with patch.object(get_data, "_github_client", lambda token: Client()):
            get_data._register_accounts({}, accounts)
            self.assertEqual(get_data._get_user_data(1, "token"), {"id": 1})   # from REST
        get_data._reset_profile_cache()
        return posts

    def test_an_outage_ends_the_lookups(self):
        self.assertEqual(self.lookups(requests.exceptions.ConnectionError("down")), [100])

    def test_another_error_goes_on_with_the_next_batch(self):
        self.assertEqual(self.lookups(GithubException(403, {"message": "Forbidden"}, None)), [100, 50])

    def test_a_fault_in_the_code_is_raised(self):
        with self.assertRaises(KeyError):
            self.lookups(KeyError("bug"))


class ScopeTest(unittest.TestCase):
    """Without the scope read:project, GraphQL refuses the project of board events, or board events as a whole: what it
    refuses is left out, and the other details are still added."""

    TYPES = [("ADDED_TO_PROJECT_V2_EVENT", "AddedToProjectV2Event"), ("CONNECTED_EVENT", "ConnectedEvent")]

    def details(self, refuse):
        """`_set_details` on an issue with a board event and a link, with a GraphQL that refuses the fields at the columns
        that `refuse(line)` gives (0 for none)."""
        raws = [{"event": "added_to_project_v2", "node_id": "A1"}, {"event": "connected", "node_id": "C1"}]
        queries = []

        def graphql(requester, query, variables, attempts=5, missing_ok=False):
            queries.append(query)
            locations = [{"line": i + 1, "column": column} for i, line in enumerate(query.split("\n")) for column in [refuse(line)] if column]
            if locations:
                raise get_data._InsufficientScopes([{"type": "INSUFFICIENT_SCOPES", "locations": locations,
                                                     "message": "Your token has not been granted the required scopes"}], query)
            nodes = [{"__typename": "ConnectedEvent", "id": "C1", "subject": graphql_item(5), "source": graphql_item(9, "PullRequest")}]
            if "AddedToProjectV2Event" in query:
                nodes.append(dict({"__typename": "AddedToProjectV2Event", "id": "A1", "wasAutomated": False},
                                  **({"project": {"number": 7, "title": "Board", "url": "u"}} if "project {" in query else {})))
            return {"p0": {"issueOrPullRequest": {"timelineItems": {"totalCount": len(nodes), "pageInfo": {"hasNextPage": False},
                                                                     "nodes": nodes}}}}
        get_data._reset_enrichment()
        with patch.object(get_data, "_graphql", graphql), patch.object(get_data, "_types_of", lambda requester, kind: self.TYPES):
            get_data._set_details(None, "owner", "repo", [({"number": 5}, raws)])
        return raws, queries

    def test_the_project_field_refused(self):
        raws, queries = self.details(lambda line: line.find("project {") + 1 if line.startswith("... on AddedToProjectV2Event") else 0)
        self.assertEqual(get_data._enrichment["refused_for_scope"], ["project"])
        self.assertEqual(raws[0]["details"], {"automated": False})
        self.assertEqual(raws[1]["details"]["target"]["number"], 9)
        self.assertEqual((len(queries), "project {" in queries[1]), (2, False))

    def test_board_events_refused(self):
        raws, queries = self.details(lambda line: 1 if line in ("ADDED_TO_PROJECT_V2_EVENT,", "ADDED_TO_PROJECT_V2_EVENT") else 0)
        self.assertEqual(get_data._enrichment["refused_for_scope"], ["AddedToProjectV2Event"])
        self.assertNotIn("details", raws[0])
        self.assertEqual(dict(get_data._enrichment["events_without_details"]), {"added_to_project_v2": 1})
        self.assertEqual(raws[1]["details"]["target"]["number"], 9)

    def test_another_refusal_is_raised(self):
        with self.assertRaises(get_data._InsufficientScopes):
            self.details(lambda line: 1 if line.startswith("query {") else 0)


class OmissionWarningTest(unittest.TestCase):
    def test_nothing_left_out_prints_nothing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            extract(tempfile.mkdtemp(), issues=ISSUES[:1])
        self.assertNotIn("WARNING: ", out.getvalue().replace("WARNING: Skipping", ""))

    def test_every_omission_is_printed(self):
        enrichment = dict(items_without_additions={3: "RetryError: too many 502 error responses", 2: "RetryError"},
                          review_lists_unavailable={5: "GitHub error: 403"}, releases_unavailable="GitHub error: 403",
                          branches_unavailable="GitHub error: 403", refused_for_scope=["project", "AddedToProjectV2Event"],
                          releases_capped={"v2.0.0": "10000 of 19772 commits listed"})
        summary = dict(enrichment=enrichment, completed_timelines=dict(items_not_completed={7: "GitHub error: 502"}),
                       links_unresolved={"12 source": "GitHub error: 502"})
        out = io.StringIO()
        with redirect_stdout(out):
            extractor._warn_of_omissions(summary)
        lines = [line.split("WARNING: ", 1)[1] for line in out.getvalue().splitlines()]
        self.assertEqual(lines, [
            "Items mapped without the GraphQL additions: 2 (see the summary), the first (3): RetryError: too many 502 error responses",
            "Items whose timeline was not completed: 1 (see the summary), the first (7): GitHub error: 502",
            "Pull requests without the reviews that only the review list has: 1 (see the summary), the first (5): GitHub error: 403",
            "Links to items not made: 1 (see the summary), the first (12 source): GitHub error: 502",
            "Releases whose comparison GitHub cut at 10,000 commits: 1 (see the summary), the first (v2.0.0): 10000 of 19772 commits listed",
            "No released or prereleased events, the release listing failed: GitHub error: 403",
            "Pull requests left without branches, the pull request listing failed: GitHub error: 403",
            "GraphQL refused for lack of a token scope (such as read:project), and the event details leave out: project, AddedToProjectV2Event"])


# A small Stack't database that does not come from GitHub: type names with spaces, capitals and hyphens, an object type
# and an event type without attributes, attributes first set after the object's first value, a repeated unchanged value,
# a value without a time, a duplicated event-to-object link and a removed object-to-object relation.
STACKT = """
create table object_types (id integer, description varchar);
insert into object_types values (1,'Purchase Order'),(2,'goods-receipt'),(3,'vendor'),(4,'item');
create table object_attributes (id integer, object_type_id integer, description varchar, datatype varchar);
insert into object_attributes values (10,1,'amount','double'),(11,1,'status','varchar'),(12,1,'approved','boolean'),
  (13,1,'due','timestamp'),(14,2,'qty','integer'),(15,4,'name','varchar');
create table objects (id integer, object_type_id integer, description varchar);
insert into objects values (100,1,'PO1'),(101,1,'PO2'),(102,2,'GR1'),(103,3,'V1'),(104,4,'I1'),(105,4,'I2');
create table object_attribute_values (id integer, object_id integer, object_attribute_id integer, timestamp timestamp, attribute_value varchar);
insert into object_attribute_values values (200,100,10,'2024-01-01 10:00:00','100.5'),(201,100,11,'2024-01-01 10:00:00','open'),
  (202,100,11,'2024-01-03 09:00:00','approved'),(203,100,11,'2024-01-04 09:00:00','approved'),(204,100,12,'2024-01-03 09:00:00','true'),
  (205,100,13,'2024-01-02 00:00:00','2024-02-01 00:00:00'),(206,101,10,null,'50'),(207,102,14,'2024-01-05 12:00:00','7'),
  (208,104,15,'2024-01-01 08:00:00','bolt'),(209,104,15,'2024-01-06 08:00:00','bolt M8');
create table event_types (id integer, description varchar);
insert into event_types values (20,'Create Order'),(21,'receive-goods'),(22,'pay');
create table event_attributes (id integer, event_type_id integer, description varchar, datatype varchar);
insert into event_attributes values (30,20,'channel','varchar'),(31,20,'total','double'),(32,21,'qty','integer');
create table events (id integer, event_type_id integer, timestamp timestamp, description varchar);
insert into events values (300,20,'2024-01-01 10:00:00','create PO1'),(301,20,'2024-01-02 11:00:00','create PO2'),
  (302,21,'2024-01-05 12:00:00','receive GR1'),(303,22,'2024-01-07 15:00:00','pay PO1');
create table event_attribute_values (id integer, event_id integer, event_attribute_id integer, attribute_value varchar);
insert into event_attribute_values values (400,300,30,'web'),(401,300,31,'100.5'),(402,301,30,'phone'),(403,302,32,'7');
create table relation_qualifiers (id integer, description varchar, datatype varchar);
insert into relation_qualifiers values (50,'created','varchar'),(51,'contains','varchar'),(52,'supplied by','varchar'),(53,'pays','varchar');
create table event_to_object (id integer, event_id integer, object_id integer, qualifier_id integer, qualifier_value varchar);
insert into event_to_object values (500,300,100,50,'created'),(501,301,101,50,'created'),(502,302,102,50,'created'),
  (503,302,100,51,'contains'),(504,303,100,53,'pays'),(505,303,100,53,'pays');
create table object_to_object (id integer, source_object_id integer, target_object_id integer, qualifier_id integer, timestamp timestamp, qualifier_value varchar);
insert into object_to_object values (600,100,104,51,'2024-01-01 10:00:00','contains'),(601,100,103,52,'2024-01-01 10:00:00','supplied by'),
  (602,100,105,51,'2024-01-01 10:00:00','contains'),(603,100,105,51,'2024-01-02 10:00:00',null);
create table event_to_object_attribute_value (id integer, event_id integer, object_attribute_value_id integer, qualifier_id integer, qualifier_value varchar);
"""


class OtherSourceExportTest(unittest.TestCase):
    """The OCEL 2.0 export of Stack't data from other sources than GitHub."""

    def export(self, sql="", sqlite=None):
        folder = tempfile.mkdtemp()
        db, sqlite = os.path.join(folder, "log.duckdb"), sqlite or os.path.join(folder, "log.sqlite")
        with duckdb.connect(db) as con:
            con.sql(STACKT + sql)
        out = io.StringIO()
        with redirect_stdout(out):
            pystackt.export_to_ocel2(db, "main", "ocel2", sqlite)
        self.output = out.getvalue()
        return sqlite3.connect(sqlite)

    def test_an_attribute_first_set_later_is_a_change(self):
        with closing(self.export()) as lite:
            got = lite.execute("""select ocel_time, ocel_changed_field, amount, approved, due, status from object_purchase_order
                where ocel_id = '100' order by ocel_time, ocel_changed_field nulls first""").fetchall()
            self.assertEqual(lite.execute("select ocel_time, amount from object_purchase_order where ocel_id = '101'").fetchall(),
                             [("1970-01-01 00:00:00", 50.0)])
        self.assertEqual(got, [("2024-01-01 10:00:00", None, 100.5, None, None, "open"),
                               ("2024-01-02 00:00:00", "due", None, None, "2024-02-01 00:00:00", None),
                               ("2024-01-03 09:00:00", "approved", None, 1, None, None),
                               ("2024-01-03 09:00:00", "status", None, None, None, "approved")])

    def test_type_names_that_would_share_a_table(self):
        with closing(self.export("""insert into event_types values (23,'create-order'),(24,'object'),(25,'map type');
                insert into events values (304,23,'2024-01-08 10:00:00','other'),(305,24,'2024-01-08 11:00:00','o'),(306,25,'2024-01-08 12:00:00','m');
                insert into event_attributes values (33,23,'due date','varchar'),(34,23,'it''s "quoted"','varchar');
                insert into event_attribute_values values (404,304,33,'soon'),(405,304,34,'yes');
                insert into object_types values (5,'object'); insert into objects values (106,5,'O1');""")) as lite:
            self.assertEqual(dict(lite.execute("select ocel_type, ocel_type_map from event_map_type")),
                             {"Create Order": "create_order", "receive-goods": "receive_goods", "pay": "pay", "create-order": "create_order_2",
                              "object": "object_2", "map type": "map_type_2"})
            self.assertEqual(dict(lite.execute("select ocel_type, ocel_type_map from object_map_type"))["object"], "object_2")
            self.assertEqual(lite.execute('select ocel_id, "due date", "it\'s ""quoted""" from event_create_order_2').fetchall(), [("304", "soon", "yes")])
            self.assertEqual([lite.execute(f"select count(*) from {t}").fetchone()[0] for t in ("event_create_order", "event_object_2", "event_map_type_2", "object_object_2")],
                             [2, 1, 1, 1])
            self.assertEqual(lite.execute("pragma foreign_key_check").fetchall(), [])

    def test_rows_that_ocel_cannot_hold_are_left_out_with_a_warning(self):
        with closing(self.export("""insert into events values (307,22,null,'pay without a time'),(308,99,'2024-01-08 10:00:00','unknown type');
                insert into event_to_object values (506,307,101,53,'pays'),(507,303,999,53,'pays'),(508,303,101,98,'unknown qualifier');
                insert into objects values (107,99,'unknown type');
                insert into object_to_object values (604,100,107,51,'2024-01-01 10:00:00','contains');""")) as lite:
            counts = [lite.execute(f"select count(*) from {t}").fetchone()[0] for t in ("event", "object", "event_object", "object_object")]
            self.assertEqual(lite.execute("pragma foreign_key_check").fetchall(), [])
        self.assertEqual(counts, [4, 6, 5, 3])
        self.assertIn("events without a time or a type: 2. objects without a type: 1. event-to-object relations without a qualifier, "
                      "or to an event or object that is missing or left out: 3. object-to-object relations without a qualifier, or to an "
                      "object that is missing or left out: 1.", self.output)

    def test_a_repeated_id_is_refused_before_anything_is_written(self):
        folder = tempfile.mkdtemp()
        sqlite = os.path.join(folder, "log.sqlite")
        with self.assertRaisesRegex(ValueError, "main.events has 1 rows"):
            self.export("insert into events values (303,22,'2024-01-09 00:00:00','same id');", sqlite)
        self.assertFalse(os.path.exists(sqlite))

    def test_a_failed_write_leaves_no_half_written_log(self):
        from pystackt.exporters.ocel2 import output_data
        definitions = output_data._sqlite_column_definitions
        refusing = lambda table, columns: definitions(table, columns) + (", CHECK (ocel_id = 'none')" if table == "event" else "")
        folder = tempfile.mkdtemp()
        new, existing = os.path.join(folder, "new.sqlite"), os.path.join(folder, "existing.sqlite")
        with closing(sqlite3.connect(existing)) as lite, lite:
            lite.execute("create table mine (x)")
        for sqlite in (new, existing):
            with patch.object(output_data, "_sqlite_column_definitions", refusing), self.assertRaises(duckdb.Error):
                self.export(sqlite=sqlite)
        self.assertFalse(os.path.exists(new))
        with closing(sqlite3.connect(existing)) as lite:
            self.assertEqual([t for t, in lite.execute("select name from sqlite_master where type = 'table'")], ["mine"])

    def test_a_failed_declaration_leaves_an_existing_file_as_it_was(self):
        """The tables are declared in one transaction: if that fails, SQLite rolls it back, and the tables of an earlier
        export in the file stay."""
        sqlite = os.path.join(tempfile.mkdtemp(), "earlier.sqlite")
        with closing(sqlite3.connect(sqlite)) as lite, lite:
            lite.execute("create table event (ocel_id text)")
            lite.execute("insert into event values ('earlier')")
            lite.execute("create view object_map_type as select 1 as x")   # DROP TABLE fails on a view
        with self.assertRaises(sqlite3.OperationalError):
            self.export(sqlite=sqlite)
        with closing(sqlite3.connect(sqlite)) as lite:
            self.assertEqual(lite.execute("select ocel_id from event").fetchall(), [("earlier",)])
            self.assertEqual(lite.execute("select type, name from sqlite_master order by name").fetchall(),
                             [("table", "event"), ("view", "object_map_type")])
