"""Offline tests for the GitHub extractor and the OCEL 2.0 export. No token or network needed: the GitHub
boundary is replaced by fake payloads shaped like GitHub's REST responses.

Run from the repository root:  python -m unittest discover -s tests
"""
import base64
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


def extract(folder, issues=None, events=None, **options):
    db = os.path.join(folder, "log.duckdb")
    issues = ISSUES if issues is None else issues
    events = events or (lambda item: [SimpleNamespace(raw_data=e) for e in item.timeline])
    with patch.object(extractor, "_connect_to_github_repo", lambda *args: None), \
         patch.object(extractor, "_get_issues", lambda repo, max_issues, only_closed=True, skipped=None: (issues, len(issues))), \
         patch.object(extractor, "_get_events", events), \
         patch.object(mapper, "_get_user_data", fake_profile):
        summary = pystackt.get_github_log("offline", "owner", "repo", None, quack_db=db, **options)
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
    """Accounts seen in fetched timelines are looked up together (GraphQL `nodes`); anything GraphQL does not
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
        # The issue payload holds the current milestone and state reason of #1; the created event must not.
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
    with patch.object(extractor, "_get_pull_heads", lambda repo: HEADS), \
         patch.object(extractor, "_get_repository_activity", lambda repo: [dict(r) for r in ACTIVITY]):
        return extract(tempfile.mkdtemp(), issues=PUSH_ISSUES, **options)[0]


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
        with patch.object(extractor, "_get_pull_heads", refuse), patch.object(extractor, "_get_repository_activity", refuse):
            db, _ = extract(tempfile.mkdtemp(), issues=PUSH_ISSUES)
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
        and reopenings (`changes`; by default its one closing)."""
        assigned = mapper._assign_pushes(heads, activity, "owner/repo")
        changes = changes or {n: [(mapper._parse_time(h["closed_at"]), "closed")] if h["closed_at"] else [] for n, h in heads.items()}
        return {n: [r["id"] for r in mapper._while_open(rs, changes[n])] for n, rs in assigned.items()}

    def test_window_rules(self):
        activity = [record(1, "2024-01-01T00:00:00Z", ref="refs/heads/other"),   # the record starts here
                    record(2, "2024-01-05T00:00:00Z"),    # before #2 opened; the branch's creation is not in the record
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
        repo = SimpleNamespace(url="/repos/owner/repo", get_issue=get_issue)   # what a lazy client's repository holds
        listed = [SimpleNamespace(number=5), SimpleNamespace(number=3)]
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [5, 3, 4])
        self.assertEqual(requested, [4, 2, 1])
        requested.clear()
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, False, True, {})], [5, 3, 4])
        self.assertEqual(requested, [4])   # between 3 and 5 only
        answers[4] = dict(answers[4], state="open")
        self.assertEqual([i.number for i in get_data._with_unlisted(repo, listed, True, True, {})], [5, 3])     # closed issues only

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
