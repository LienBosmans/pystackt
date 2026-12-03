"""Offline tests for the GitHub extractor and the OCEL 2.0 export. No token or network needed: the GitHub
boundary is replaced by fake payloads shaped like GitHub's REST responses.

Run from the repository root:  python -m unittest discover -s tests
"""
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
from github.GithubException import GithubException, UnknownObjectException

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


def extract(folder, **options):
    db = os.path.join(folder, "log.duckdb")
    with patch.object(extractor, "_connect_to_github_repo", lambda *args: None), \
         patch.object(extractor, "_get_issues", lambda repo, max_issues, only_closed=True: (ISSUES, len(ISSUES))), \
         patch.object(extractor, "_get_events", lambda item: [SimpleNamespace(raw_data=e) for e in item.timeline]), \
         patch.object(mapper, "_get_user_data", fake_profile):
        pystackt.get_github_log("offline", "owner", "repo", None, quack_db=db, **options)
    return db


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
        self.db = extract(self.folder)

    def attributes(self):
        return dict(((e, a), v) for e, a, v in rows(self.db, """
            select t.description || ' ' || e.description, a.description, v.attribute_value from main.event_attribute_values v
            join main.event_attributes a on a.id = v.event_attribute_id join main.events e on e.id = v.event_id
            join main.event_types t on t.id = e.event_type_id"""))

    def test_extended_event_attributes(self):
        values = self.attributes()
        self.assertEqual(values[("labeled labeled (#2)", "label")], "enhancement")
        self.assertEqual(values[("reviewed reviewed (#2)", "review_state")], "approved")
        self.assertEqual(values[("cross-referenced cross-referenced (#2)", "source_issue")], "https://github.com/other/repo/pull/9")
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

    def test_failed_issue_leaves_no_trace(self):
        issues = {d for d, in rows(self.db, """select o.description from main.objects o join main.object_types t
            on t.id = o.object_type_id where t.description = 'issue'""")}
        self.assertEqual(issues, {"#1", "#2", "#3"})
        self.assertEqual(rows(self.db, "select count(*) from main.events where description like '%(#4)%'"), [(0,)])
        users = {d for d, in rows(self.db, "select description from main.objects where description like 'user:%'")}
        self.assertNotIn("user:4", users)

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

    def test_compatibility_switches(self):
        db = extract(tempfile.mkdtemp(), extended_attributes=False, deduplicate_commits=False, link_cross_references=False)
        types = {t for t, in rows(db, "select description from main.object_types")}
        self.assertEqual(types, {"issue", "user", "team", "commit"})
        qualifiers = {q for q, in rows(db, "select description from main.relation_qualifiers")}
        self.assertNotIn("source", qualifiers)
        names = {a for a, in rows(db, "select distinct description from main.event_attributes")}
        self.assertEqual(names, {"author_association"})
        commits = rows(db, """select count(*) from main.objects o join main.object_types t on t.id = o.object_type_id
            where t.description = 'commit'""")
        self.assertEqual(commits, [(2,)])

    def test_prefetch_workers_give_the_same_tables(self):
        by_number = {item.raw_data["number"]: item for item in ISSUES}
        with patch.object(extractor, "_issue_for_thread", lambda issue_data, token: by_number[issue_data["number"]]):
            parallel = extract(tempfile.mkdtemp(), prefetch_workers=3)
        for table in ("objects", "object_attribute_values", "events", "event_attribute_values", "event_to_object",
                      "object_to_object"):
            self.assertEqual(rows(self.db, f"select * from main.{table} order by all"),
                             rows(parallel, f"select * from main.{table} order by all"), table)


class OCEL2ExportTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.db = extract(folder)
        self.sqlite = os.path.join(folder, "log.sqlite")
        pystackt.export_to_ocel2(self.db, "main", "ocel2", self.sqlite)
        self.lite = sqlite3.connect(self.sqlite)

    def tearDown(self):
        self.lite.close()

    def test_attribute_columns_in_alphabetical_order(self):
        # a fixed order, so that two exports of the same data are the same file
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


if __name__ == "__main__":
    unittest.main()
