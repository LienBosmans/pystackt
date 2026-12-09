import base64
from collections import Counter
import copy
from datetime import datetime, timezone
from functools import lru_cache
import json
import re
import time
from types import SimpleNamespace
from urllib.parse import quote, urlparse

from github import Github
from github import Auth
from github.GithubException import GithubException, RateLimitExceededException, UnknownObjectException
from github.GithubRetry import GithubRetry
from github.Requester import HTTPSRequestsConnectionClass, Requester
import requests
from urllib3.exceptions import MaxRetryError

# GitHub's maximum page size for list endpoints. PyGithub defaults to 30, which triples the number of
# requests for the issue listing and for every timeline longer than 30 events. Pages are still returned
# in server order, so the data are identical.
PER_PAGE = 100

# PyGithub (since 2.1) sleeps until 0.25 s have passed since the end of the previous request, before every request.
# The extractor only reads (GET) and sends one request at a time, which is what GitHub's guidance asks for, and
# GitHub asks for a pause only between POST, PATCH, PUT and DELETE requests. The pause therefore only adds
# about 0.25 s to every request. Rate-limit responses are still handled by PyGithub's GithubRetry.
SECONDS_BETWEEN_REQUESTS = None

# GithubRetry repeats a request after a server error or a lost connection, by default at once and up to 10 times.
# GitHub ends a request that runs longer than 10 s with a 502 or 504 and asks to try again later, so the repeats wait
# 0, 10, 20, 40 and 80 s and then 120 s each (urllib3's backoff). RETRY_TOTAL repeats wait about an hour in all, so that
# an outage of GitHub or of the network shorter than that does not end an extraction that runs for hours.
RETRY_BACKOFF = 5
RETRY_TOTAL = 35

# GithubRetry acts before the response body is read. A response that breaks off while it is read (requests'
# `ChunkedEncodingError`, or a `ConnectionError` such as a read timeout) is not repeated by PyGithub, so the client
# repeats it, at most this many times in all, after waits of 5, 10, 20 and 40 s.
BROKEN_READ_ATTEMPTS = 5


class _Retry(GithubRetry):
    '''PyGithub's GithubRetry, which also waits out a rate limit that GitHub answers with 429 instead of 403 (its
    documentation names both, and GithubRetry repeats a 429 only when it has a `retry-after` header): until
    `x-ratelimit-reset` when `x-ratelimit-remaining` is 0, and otherwise for `secondary_rate_wait` (60 s).'''

    def __init__(self,**kwargs):
        kwargs.setdefault('status_forcelist',list(range(500,600)) + [429])
        super().__init__(**kwargs)

    def increment(self,method=None,url=None,response=None,error=None,_pool=None,_stacktrace=None):
        retry = super().increment(method,url,response,error,_pool,_stacktrace)
        if response is not None and response.status == 429 and 'Retry-After' not in response.headers:
            reset = response.headers.get('X-RateLimit-Reset') or ''
            wait = (int(reset) - time.time() + 1 if response.headers.get('X-RateLimit-Remaining') == '0' and reset.isdigit()
                    else self.secondary_rate_wait)
            wait = max(wait,retry.get_backoff_time())
            retry.get_backoff_time = lambda: wait
        return retry


class _RepeatingConnection(HTTPSRequestsConnectionClass):
    '''PyGithub's HTTPS connection, which repeats a request whose response broke off while it was read. Every request
    of the extractor reads (GET, or a GraphQL query), so repeating one changes nothing on GitHub. A `ConnectionError`
    that wraps urllib3's `MaxRetryError` comes after GithubRetry's own repeats and is raised at once.'''

    def getresponse(self):
        for attempt in range(BROKEN_READ_ATTEMPTS):
            try:
                return super().getresponse()
            except (requests.exceptions.ChunkedEncodingError,requests.exceptions.ConnectionError) as e:
                if attempt == BROKEN_READ_ATTEMPTS - 1 or (e.args and isinstance(e.args[0],MaxRetryError)):
                    raise
                time.sleep(RETRY_BACKOFF * 2 ** attempt)


@lru_cache(maxsize=None)
def _github_client(github_access_token:str) -> Github:
    '''Returns one PyGithub client per access token. Re-using the client avoids setting up a new
    connection for every user lookup and keeps a single view of the rate limit.
    The client is lazy from PyGithub 2.9 on (earlier versions fetch every object when it is made): an object is fetched
    when a value that its listing payload lacks is read.'''

    auth = Auth.Token(github_access_token)
    client = Github(auth=auth, per_page=PER_PAGE, seconds_between_requests=SECONDS_BETWEEN_REQUESTS, lazy=True,
                    retry=_Retry(total=RETRY_TOTAL,backoff_factor=RETRY_BACKOFF))
    # PyGithub sets the connection class per requester when the client is made (a private attribute, as `_rawData`),
    # and creates the first connection at the first request, so this client alone uses `_RepeatingConnection`
    client.requester._Requester__connectionClass = _RepeatingConnection
    return client


def _connect_to_github_repo(github_access_token:str,repo_owner:str,repo_name:str):
    '''Creates a connection to a Github repository defined by repo_owner/repo_name, using the github_access_token.
    The repository is fetched here (PyGithub 2.9 and later would wait until a value that the name does not give is
    read), so that a wrong name or a missing permission is a 404 at once, and its address and full name are GitHub's:
    those of a renamed repository too, and in GitHub's case. PyGithub follows GitHub's redirect from a former name
    without the query string, so a listing at the former address would lose its parameters (`state=closed` among
    them).'''

    g = _github_client(github_access_token)
    return g.get_repo(f"{repo_owner}/{repo_name}").complete()

def _get_issues(repo,max_issues:int=10,only_closed:bool=True,skipped:dict=None):
    '''Get the last (order by creation date) `num_issues` issues from
    the given Github repository. By default the last 10 closed issues are returned.
    If num_isses is None, then all issues are returned. Issues that the listing skips are added at the end, and
    numbers that cannot be requested go into `skipped` (see `_with_unlisted`).'''

    if only_closed:
        state = 'closed'
    else:
        state = 'all'

    issues = repo.get_issues(state=state , sort='created', direction='desc')
    # num_issues = issues.totalCount    # bug in PyGithub, totalCount returns 0
    try:
        estimated_num_issues = int(issues[0].number) # works because sorted desc
    except IndexError:   # a repository without (closed) issues
        return iter(()),0

    if max_issues is not None:
        issues = issues[:max_issues]
        issue_count = min(max_issues, estimated_num_issues)
    else:
        issue_count = estimated_num_issues

    return _with_unlisted(repo,issues,max_issues is None,only_closed,{} if skipped is None else skipped),issue_count


def _with_unlisted(repo,listing,everything:bool,only_closed:bool,skipped:dict):
    '''Yields each listed issue once, then those the listing skipped. The listing is read page by page while the
    extraction runs, newest first, so an issue opened in the meantime moves the others down and the last issue of a
    page comes again on the next page, while an issue deleted in the meantime moves them up and one is not listed.
    GitHub's listing also leaves out a few issues that `GET /issues/{number}` returns. Every number below the newest
    listed one (or, for a partial listing, between the oldest and the newest) that the listing did not return is
    requested once. With `only_closed`, the open issues are not wanted, and their numbers are read from the listing of
    open issues instead (100 per request, down to the oldest number of the range): only an open issue that this
    listing misses, or every one if it fails, is requested and then passed over. Numbers without an issue of this
    repository are passed over too: deleted issues (404, 410), discussions (404) and issues transferred to another
    repository. For a transferred issue GitHub answers with a redirect: PyGithub follows one to a full
    address, and the repository check below passes the issue over, but refuses one to a relative location with a
    RuntimeError. A number that fails otherwise goes into `skipped` (number: message), as a skipped issue does.'''

    seen = set()
    for issue in listing:
        if issue.number in seen:
            continue
        seen.add(issue.number)
        yield issue
    if not seen:
        return
    newest,bottom = max(seen),(0 if everything else min(seen))
    if only_closed:
        try:
            for issue in repo.get_issues(state='open',sort='created',direction='desc'):
                if issue.number <= bottom:
                    break
                seen.add(issue.number)
        except (GithubException,requests.exceptions.RequestException):
            pass
    for number in range(newest - 1, bottom, -1):
        if number in seen:
            continue
        try:
            issue = repo.get_issue(number)   # PyGithub before 2.9 sends the request here, later versions at `raw_data`
            data = issue.raw_data
        except GithubException as e:
            if e.status not in (404, 410):
                skipped[number] = f"GitHub error: {e}"
            continue
        except RuntimeError as e:
            if 'redirected' in str(e):
                continue
            raise
        # a lazy repository holds its URL as a path, a fetched one as a full address
        if (urlparse(data.get('repository_url') or '').path.lower() == urlparse(repo.url).path.lower()
                and (data.get('state') == 'closed' or not only_closed)):
            yield issue

class _PullHeads(dict):
    """Pull request number -> head branch, head repository, target branch, whether the head is in a fork, opening and
    closing time, from the pull request listing (one request per 100 pull requests, since the listing payload is read
    instead of one request per pull request). The head repository is missing when the fork was deleted, while the head's
    label (`owner:branch`) stays, so a fork is told by the label's owner, which differs from the target's.

    The listing is read newest first and only as far as asked: `read_down_to(number)` reads until it has passed
    `number`, and `read_down_to(0)` reads it all. Items are mapped newest first, so an extraction of the newest items
    reads only the pages that hold them. A pull request opened while the listing is read moves the others down, so
    that one can come twice. If the listing fails (for example a token without access to pull requests), the pull
    requests that it has not given get no branches, and `error` holds the message."""

    def __init__(self,repo):
        super().__init__()
        self._pulls = iter(repo.get_pulls(state="all",sort="created",direction="desc"))
        self._lowest = None
        self.error = None

    def read_down_to(self,number:int) -> None:
        while self._pulls is not None and (self._lowest is None or self._lowest > number):
            try:
                pull = next(self._pulls,None)
            except Exception as e:   # any failure ends the listing (a generator that raised gives nothing more)
                self.error,pull = f"{type(e).__name__}: {e}"[:300],None
            if pull is None:
                self._pulls = None
                return
            data = _get_issue_data(pull)
            head,base = data.get("head") or {},data.get("base") or {}
            owner = lambda side: (side.get("label") or "").partition(":")[0] or None
            self[data["number"]] = {"head_ref":head.get("ref"),"head_repo":(head.get("repo") or {}).get("full_name"),
                                    "base_ref":base.get("ref"),
                                    "from_fork":owner(head) != owner(base) if owner(head) and owner(base) else None,
                                    "created_at":data.get("created_at"),"closed_at":data.get("closed_at")}
            self._lowest = data["number"] if self._lowest is None else min(self._lowest,data["number"])


def _get_pull_heads(repo) -> _PullHeads:
    """The branches of the repository's pull requests, read from the listing as far as asked (see `_PullHeads`)."""
    return _PullHeads(repo)


ACTIVITY_FIELDS = ("id","timestamp","activity_type","ref","before","after","actor")


def _get_repository_activity(repo) -> list:
    """Every record of the repository's activity (`GET /repos/{owner}/{repo}/activity`): pushes, force-pushes, branch
    creations and deletions, with the branch head before and after and GitHub's time, oldest first, 100 per request.
    GitHub keeps these records only from some date on (for camunda/camunda-modeler, from 7 March 2023)."""

    records,url,parameters = [],f"{repo.url}/activity",{"per_page":100,"direction":"asc"}
    while url:
        headers,page = repo._requester.requestJsonAndCheck("GET",url,parameters=parameters)
        records.extend({key:record.get(key) for key in ACTIVITY_FIELDS} for record in (page or []))
        url,parameters = _next_page(headers),None
    return records


def _next_page(headers) -> str:
    """The `rel="next"` URL of a Link header, or None."""
    link = (headers or {}).get("link") or (headers or {}).get("Link") or ""
    for part in link.split(","):
        url,_,rel = part.partition(";")
        if 'rel="next"' in rel:
            return url.strip()[1:-1]
    return None


def _parse_time(timestamp:str) -> datetime:
    return datetime.fromisoformat(timestamp.replace('Z','+00:00'))


def _get_issue_data(issue) -> dict:
    '''Returns the issue data as delivered by the issue listing.
    For an issue that comes from a listing, `issue.raw_data` first sends `GET /issues/{number}` to "complete"
    the object, although the listing already contains every field the mapper reads. Reading the listing
    payload saves one request per issue. Falls back to `raw_data` for objects without a listing payload
    (a lazy object created by `get_issue` only holds its url until it is completed).'''

    listing_payload = getattr(issue, "_rawData", None)
    if listing_payload and "number" in listing_payload:
        return listing_payload
    return issue.raw_data

def _get_events(issue) -> list:
    '''The item's timeline: GitHub's REST timeline, completed through GraphQL when it may have reached GitHub's limit
    on listed issue events (see `_complete_timeline`), from the comparison of base and head when it lists 250 commits
    (see `_complete_commits`) and from the review list (see `_with_review_list`), and with a closing that GitHub lacks
    (see `_with_closing`). An error of the REST timeline is raised, so that the item is skipped. An addition that fails
    (see `_optional`) is left out, and the item is listed in `_completion['items_not_completed']` or
    `_enrichment['review_lists_unavailable']`.'''

    events = list(_one_event_per_comment(issue.get_timeline()))
    if sum(event.raw_data.get('event') not in LISTED_IN_FULL for event in events) >= COMPLETE_FROM:
        events = _optional(_complete_timeline,issue,events,_completion,'items_not_completed')
    if sum(event.raw_data.get('event') == 'committed' for event in events) >= COMMITS_LISTED:
        events = _optional(_complete_commits,issue,events,_completion,'items_not_completed')
    events = _optional(_with_review_list,issue,events,_enrichment,'review_lists_unavailable')
    return _with_closing(_get_issue_data(issue),events)


def _failure(e:Exception) -> str:
    return f"{type(e).__name__}: {e}"[:300]


def _optional(step,issue,events:list,counts:dict,failures:str) -> list:
    '''`step(issue, events)`, or `events` as they were when it fails with an error of GitHub, of the network or of
    GraphQL (after the repeats, see RETRY_BACKOFF), and then `counts[failures]` (`counts` is `_completion` or
    `_enrichment`) gives the error for the item. Each step changes its counts only when it succeeds. Other errors, such
    as a fault in the code, are raised.'''

    try:
        return step(issue,events)
    except ADDITION_ERRORS as e:
        counts[failures][_get_issue_data(issue)['number']] = _failure(e)
        return events


def _with_review_list(issue,events:list) -> list:
    '''Adds to a pull request's timeline the reviews of GitHub's review list (`GET /repos/{owner}/{repo}/pulls/{n}/reviews`,
    page by page, one request per 100 reviews) that the timeline leaves out, mostly reviews that consist only of replies
    in review threads. They are given in the timeline's form (the state in lower case), placed by time and marked
    `completed_from` ('review_list') in their payload. Pending reviews, which only their author sees, are passed over.
    `_enrichment['reviews_added']` gives their number per pull request.'''

    data = _get_issue_data(issue)
    if not data.get('pull_request'):
        return events
    owner,name = urlparse(issue.url).path.split('/')[2:4]
    listed = {event.raw_data.get('id') for event in events if event.raw_data.get('event') == 'reviewed'}
    added,url,parameters = [],f"/repos/{owner}/{name}/pulls/{data['number']}/reviews",{"per_page":100}
    while url:
        headers,page = issue._requester.requestJsonAndCheck("GET",url,parameters=parameters)
        added += [dict(review,event='reviewed',state=review['state'].lower(),completed_from='review_list') for review in page or []
                  if review.get('id') not in listed and review.get('submitted_at') and review.get('state') not in (None,'PENDING')]
        url,parameters = _next_page(headers),None
    if not added:
        return events
    _enrichment['reviews_added'][data['number']] = len(added)
    return _insert_by_time(events,added)


def _with_closing(issue_data:dict,events:list) -> list:
    '''GitHub has no `closed` event for a few closed items. When the item is closed and its last `closed` or `reopened`
    event is not a closing, a `closed` event is added at the item's closing time (`closed_at`), without an actor, with
    the item's state reason and `inferred_from` set to `closed_at`. A reopening later than `closed_at` means that the
    item was reopened after the listing, and then nothing is added.'''

    closed_at = issue_data.get('closed_at')
    if issue_data.get('state') != 'closed' or not closed_at:
        return events
    changes = [event.raw_data for event in events if event.raw_data.get('event') in ('closed','reopened')]
    if changes and (changes[-1]['event'] == 'closed' or (changes[-1].get('created_at') or '') > closed_at):
        return events
    return _insert_by_time(events,[{'event':'closed','created_at':closed_at,'actor':None,
                                    'state_reason':issue_data.get('state_reason'),'inferred_from':'closed_at'}])


def _one_event_per_comment(timeline):
    '''The timeline with every `line-commented` and `commit-commented` record (comments on a line of the diff or on a
    commit, grouped, without a time of their own) replaced by one event per comment, with its time and author.'''

    for event in timeline:
        raw = event.raw_data
        if raw.get('event') in ('line-commented','commit-commented'):
            for comment in raw.get('comments') or []:
                yield SimpleNamespace(raw_data={'event':raw['event'],'created_at':comment.get('created_at'),
                                                'actor':comment.get('user'),'author_association':comment.get('author_association')})
        else:
            yield event


# GitHub lists at most 310 issue events per item: the REST timeline, the REST event list and GraphQL's timeline all stop
# at the 310th, and event types that the timeline does not show count too. Comments, reviews and cross-references are
# listed in full, and commits up to COMMITS_LISTED. GraphQL's timeline filtered by one event type returns the later events, again
# at most 310 of that type. An item whose REST timeline has at least COMPLETE_FROM issue events is completed from there,
# which needs one GraphQL query per 100 events of its most frequent type (about one point of the GraphQL rate limit).
LISTED_IN_FULL = ('commented','reviewed','committed','cross-referenced','line-commented','commit-commented')
EVENTS_LISTED = 310
COMPLETE_FROM = 200
# GitHub's timeline lists at most 250 commits of a pull request, as do its commit list (`GET /pulls/{n}/commits`) and
# GraphQL's `commits`. The comparison of the pull request's base and head lists every commit when it is read page by
# page, 100 per request.
COMMITS_LISTED = 250
# GraphQL timeline item types that are not issue events (they are listed in full by the REST timeline)
NOT_ISSUE_EVENTS = {'IssueComment','PullRequestCommit','PullRequestCommitCommentThread','PullRequestReview',
                    'PullRequestReviewThread','PullRequestRevisionMarker','CrossReferencedEvent'}
# Event types whose REST form holds only the actor and the time besides the ids, taken from GraphQL. Every other missing
# event is requested from REST by its id, which gives it in the timeline's form, with the name a label had at the time
# (GraphQL gives the current name of a renamed label).
FROM_GRAPHQL = {'MentionedEvent':'mentioned','SubscribedEvent':'subscribed','UnsubscribedEvent':'unsubscribed'}
_ACCOUNT = ('__typename ... on Actor { login url } ... on User { databaseId id } ... on Bot { databaseId id } '
            '... on Mannequin { databaseId id } ... on Organization { databaseId id }')
# Rate-limit waits for one GraphQL query before it stops with an error, as GitHub asks. Without a time from GitHub they
# last 1, 2, 4, 8, 16 and 32 minutes.
RATE_LIMIT_WAITS = 6

_timeline_types = {}       # 'Issue' or 'PullRequest' -> [(item type, GraphQL type)] of the issue events
_completion = {}           # summary of the completed timelines, see `_reset_completion`


def _reset_completion() -> None:
    '''Forgets the completed timelines of a previous extraction in the same Python process.'''
    _completion.clear()
    _completion.update(items_checked=0,items_completed=[],events_added=Counter(),types_at_listing_limit={},
                       listed_by_rest_only={},events_unavailable={},types_unavailable=set(),commits_added={},
                       commits_unmatched={},items_not_completed={})


_reset_completion()


def _complete_timeline(issue,events:list) -> list:
    '''Adds to `events` (the REST timeline) the issue events that GitHub's listing left out: the events of GraphQL's
    timeline, filtered by event type, whose node id the REST timeline lacks. Events of the FROM_GRAPHQL types are taken
    from GraphQL if GraphQL gives the same actor for every event of that type that the REST timeline lists, and every
    other added event is requested from REST. The added events are placed by time among the REST events and marked
    `completed_from` ('graphql' or 'issue_event') in their payload, which the log does not store. `_completion`
    reports the types with 310 events in GraphQL, which may lack later ones even there (`types_at_listing_limit`), the
    REST events that GraphQL does not list (`listed_by_rest_only`) and the events that REST did not return
    (`events_unavailable`).'''

    data = _get_issue_data(issue)
    number = data['number']
    kind = 'PullRequest' if data.get('pull_request') else 'Issue'
    owner,name = urlparse(issue.url).path.split('/')[2:4]
    requester = issue._requester

    nodes = _timeline_nodes(requester,kind,owner,name,number)
    listed = {event.raw_data['node_id']:event.raw_data for event in events if event.raw_data.get('node_id')}
    in_graphql = {node['id'] for typed in nodes.values() for node in typed}
    rest_only = Counter(event.raw_data['event'] for event in events
                        if event.raw_data.get('event') not in LISTED_IN_FULL and event.raw_data.get('node_id') not in in_graphql)
    added,at_limit,unavailable = [],[],[]
    for graphql_type,typed in nodes.items():
        if len(typed) >= EVENTS_LISTED:
            at_limit.append(graphql_type)
        missing = [node for node in typed if node['id'] not in listed]
        convert = graphql_type in FROM_GRAPHQL and all(
            _actor_and_time(listed[node['id']]) == _actor_and_time(_from_graphql(graphql_type,node))
            for node in typed if node['id'] in listed)
        for node in missing:
            event = _from_graphql(graphql_type,node) if convert else _issue_event(requester,owner,name,node['id'])
            if event is None:
                unavailable.append(node['id'])
            else:
                added.append(event)
    # the counts change only now, so that a completion that fails halfway leaves them as they were
    _completion['items_checked'] += 1
    for key,value in (('listed_by_rest_only',dict(rest_only)),('types_at_listing_limit',at_limit),('events_unavailable',unavailable)):
        if value:
            _completion[key][number] = value
    if not added:
        return events
    _completion['items_completed'].append(number)
    _completion['events_added'].update(event['event'] for event in added)
    return _insert_by_time(events,added)


def _complete_commits(issue,events:list) -> list:
    '''Adds to `events` the commits of a pull request that GitHub's timeline leaves out past COMMITS_LISTED: the commits
    of the comparison of its base and head (`GET /repos/{owner}/{repo}/compare/{base}...{head}`, page by page) whose SHA
    the timeline lacks, in the timeline's form, after the last listed commit and marked `completed_from` ('compare') in
    their payload. `_completion['commits_added']` gives their number per pull request, and `commits_unmatched` the pull
    requests whose own count of commits differs from the listed and added ones together.'''

    number = _get_issue_data(issue)['number']
    owner,name = urlparse(issue.url).path.split('/')[2:4]
    requester = issue._requester
    _,pull = requester.requestJsonAndCheck("GET",f"/repos/{owner}/{name}/pulls/{number}")
    listed = {event.raw_data.get('sha') for event in events if event.raw_data.get('event') == 'committed'}
    added,url,parameters = [],f"/repos/{owner}/{name}/compare/{pull['base']['sha']}...{pull['head']['sha']}",{"per_page":100}
    while url:
        headers,page = requester.requestJsonAndCheck("GET",url,parameters=parameters)
        added += [{'event':'committed','sha':c['sha'],'html_url':c.get('html_url'),'message':c['commit'].get('message'),
                   'author':c['commit'].get('author'),'committer':c['commit'].get('committer'),'completed_from':'compare'}
                  for c in page.get('commits') or [] if c['sha'] not in listed]
        url,parameters = _next_page(headers),None
    if len(listed) + len(added) != pull['commits']:
        _completion['commits_unmatched'][number] = {'pull_request':pull['commits'],'listed_and_added':len(listed) + len(added)}
    if not added:
        return events
    _completion['commits_added'][number] = len(added)
    last = max(i for i,event in enumerate(events) if event.raw_data.get('event') == 'committed')
    return events[:last+1] + [SimpleNamespace(raw_data=commit) for commit in added] + events[last+1:]


def _insert_by_time(events:list,added:list) -> list:
    '''`events` (REST timeline objects, in GitHub's order) with `added` (REST-shaped dicts) placed before the first
    REST event that is later. REST events keep their order. A `committed` event (timed by git) does not move the
    point of insertion.'''

    pending = sorted(added,key=_event_time)
    merged,j = [],0
    for event in events:
        raw = event.raw_data
        when = _event_time(raw)
        if when is not None and raw.get('event') != 'committed':
            while j < len(pending) and _event_time(pending[j]) < when:
                merged.append(SimpleNamespace(raw_data=pending[j]))
                j += 1
        merged.append(event)
    merged.extend(SimpleNamespace(raw_data=e) for e in pending[j:])
    return merged


def _event_time(raw:dict):
    return raw.get('submitted_at') if raw.get('event') == 'reviewed' else raw.get('created_at')


def _actor_and_time(event:dict) -> tuple:
    actor = event.get('actor') or {}
    return (event.get('event'),event.get('created_at'),*(actor.get(key) for key in ('id','login','html_url','type','node_id')))


def _rest_account(account):
    '''A GraphQL account (selected with `_ACCOUNT`) in the shape of REST's account summary, or None.'''
    if not account:
        return None
    login = account.get('login')
    if account.get('__typename') == 'Bot' and login and not login.endswith('[bot]'):
        login += '[bot]'   # REST's login of a GitHub App
    return {'id':account.get('databaseId'),'login':login,'html_url':account.get('url'),
            'type':account.get('__typename'),'node_id':account.get('id')}


def _from_graphql(graphql_type:str,node:dict) -> dict:
    '''A GraphQL event of a FROM_GRAPHQL type in the shape of a REST timeline event. REST, like GraphQL, gives these
    events of a deleted account no actor.'''
    return {'event':FROM_GRAPHQL[graphql_type],'node_id':node['id'],'created_at':node['createdAt'],
            'actor':_rest_account(node.get('actor')),'completed_from':'graphql'}


def _issue_event(requester,owner:str,name:str,node_id:str):
    '''An issue event from REST by its node id, in the timeline's form (without the issue it belongs to), or None if
    REST does not return it.'''
    try:
        _,event = requester.requestJsonAndCheck("GET",f"/repos/{owner}/{name}/issues/events/{_database_id(node_id)}")
    except (GithubException,ValueError) as e:
        if isinstance(e,GithubException) and e.status not in (404,410):
            raise
        return None
    if event.get('node_id') != node_id:
        return None
    event.pop('issue',None)
    event['completed_from'] = 'issue_event'
    return event


def _database_id(node_id:str) -> int:
    '''The database id in a GitHub node id. An older node id is the base64 of "<length>:<type><id>". A newer one is a
    prefix, "_" and the base64 (URL alphabet) of a MessagePack array of integers whose last element is the id.'''
    if '_' not in node_id:
        found = re.search(rb'(\d+)$',base64.b64decode(node_id))
        if not found:
            raise ValueError(f"no id in node id {node_id}")
        return int(found.group(1))
    packed = node_id.split('_',1)[1]
    packed = base64.urlsafe_b64decode(packed + '=' * (-len(packed) % 4))
    if not 0x90 < packed[0] <= 0x9f:
        raise ValueError(f"node id {node_id} is not an array")
    values,i = [],1
    while i < len(packed):
        if packed[i] < 0x80:                   # positive fixint
            values.append(packed[i])
            i += 1
        elif 0xcc <= packed[i] <= 0xcf:        # uint 8, 16, 32 or 64
            size = 1 << (packed[i] - 0xcc)
            values.append(int.from_bytes(packed[i + 1:i + 1 + size],'big'))
            i += 1 + size
        else:
            raise ValueError(f"node id {node_id} holds more than integers")
    return values[-1]


def _next_cursor(connection:dict,received:int):
    '''The cursor to continue a timeline filtered by item types from, or None at its end, given the number of events
    `received` from it so far. GraphQL can end such a timeline early, with fewer events than asked for and no next page,
    when the page asked for covers its last events (seen on board status changes), and gives the rest after the last
    cursor. So a timeline that has given fewer events than its `totalCount` goes on while its pages bring events.'''

    info = connection.get('pageInfo') or {}
    if info.get('hasNextPage') or (connection.get('nodes') and received < (connection.get('totalCount') or 0)):
        return info.get('endCursor')
    return None


def _timeline_nodes(requester,kind:str,owner:str,name:str,number:int) -> dict:
    '''Every issue event of one item from GraphQL, per GraphQL type: {type: [nodes]}, with the node id and the time, and
    the actor for the FROM_GRAPHQL types. One query asks for 100 events of every type at once, and the next queries
    continue only the types with more (see `_next_cursor`). A type that GraphQL refuses because the token lacks a scope
    (project V2 events and `ConvertedFromDraftEvent` need read:project) is left out for the rest of the extraction and
    reported in `_completion['types_unavailable']`.'''

    field = 'pullRequest' if kind == 'PullRequest' else 'issue'
    found = None
    while found is None:
        types = [t for t in _types_of(requester,kind) if t[1] not in _completion['types_unavailable']]
        found = {graphql_type:[] for _,graphql_type in types}
        cursors,received = dict.fromkeys(range(len(types))),Counter()
        while cursors:
            # one connection per line: GraphQL locates a refused field by its line
            connections = '\n'.join(f't{i}: timelineItems(first: 100, after: $c{i}, itemTypes: [{types[i][0]}]) '
                                    f'{{ totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ __typename ... on {types[i][1]} '
                                    f'{{ id createdAt {f"actor {{ {_ACCOUNT} }}" if types[i][1] in FROM_GRAPHQL else ""} }} }} }}'
                                    for i in cursors)
            query = (f'query($owner: String!, $name: String!, $number: Int!, {", ".join(f"$c{i}: String" for i in cursors)}) {{\n'
                     f'rateLimit {{ remaining resetAt }} repository(owner: $owner, name: $name) {{ {field}(number: $number) {{\n'
                     f'{connections}\n}} }} }}')
            try:
                data = _graphql(requester,query,{'owner':owner,'name':name,'number':number,**{f'c{i}':c for i,c in cursors.items()}})
            except _InsufficientScopes as e:
                lines = query.split('\n')
                refused = [re.match(r't(\d+): timelineItems',lines[line - 1]) if line and 0 < line <= len(lines) else None for line in e.lines]
                if not refused or not all(refused):
                    raise GraphQLError(f"GraphQL refused fields that are not event types: {e}") from e
                _completion['types_unavailable'].update(types[int(match.group(1))][1] for match in refused)
                found = None
                break
            item = data['repository'][field]
            for i in list(cursors):   # a copy: finished types are removed
                connection = item[f't{i}']
                found[types[i][1]].extend(node for node in connection['nodes'] if node)
                received[i] += len(connection['nodes'])
                cursors[i] = _next_cursor(connection,received[i])
                if cursors[i] is None:
                    del cursors[i]
    return found


def _types_of(requester,kind:str) -> list:
    '''The issue event types of GraphQL's timeline of an issue or a pull request, read once from the schema:
    [(item type, GraphQL type)].'''

    if kind not in _timeline_types:
        data = _graphql(requester,f'''{{ union: __type(name: "{kind}TimelineItems") {{ possibleTypes {{ name fields {{ name }} }} }}
                                         enum: __type(name: "{kind}TimelineItemsItemType") {{ enumValues {{ name }} }} }}''',{})
        enum = {value['name'] for value in data['enum']['enumValues']}
        types = []
        for graphql_type in data['union']['possibleTypes']:
            name,fields = graphql_type['name'],{field['name'] for field in graphql_type['fields']}
            item_type = re.sub(r'(?<=[a-z0-9])(?=[A-Z])','_',name).upper()
            if name not in NOT_ISSUE_EVENTS and item_type in enum and {'id','createdAt'} <= fields:
                types.append((item_type,name))
        _timeline_types[kind] = types
    return _timeline_types[kind]


class _TooLarge(Exception):
    '''GraphQL refused a query that exceeds its resource limits.'''


class GraphQLError(RuntimeError):
    '''GraphQL answered with errors, or its rate limit stayed exceeded after the waits.'''


class _InsufficientScopes(Exception):
    '''GraphQL refused fields of `query` because the token lacks a scope: `locations` holds (line, column) of each
    refused field (None where GraphQL gave no location), and `lines` its line.'''
    def __init__(self,errors,query:str=''):
        self.query = query
        self.locations = [(location.get('line'),location.get('column')) for error in errors for location in error.get('locations') or [{}]]
        self.lines = [line for line,_ in self.locations]
        super().__init__(f"token lacks a scope, fields at {self.locations}: {errors[0].get('message')}")


# Errors of GitHub, of the network (after the repeats, see RETRY_BACKOFF) and of GraphQL. An addition to the REST
# payloads that meets one is left out, and the item is mapped without it.
ADDITION_ERRORS = (GithubException,requests.exceptions.RequestException,GraphQLError,_TooLarge,_InsufficientScopes)


def _unavailable(e:Exception) -> bool:
    '''Whether `e` means that GitHub could not be reached or kept failing until the repeats ran out (an outage), as
    opposed to an error of one request, which another request may not meet.'''
    return (isinstance(e,(requests.exceptions.RetryError,requests.exceptions.ConnectionError,requests.exceptions.Timeout))
            or (isinstance(e,GithubException) and (e.status or 0) >= 500))


def _graphql(requester,query:str,variables:dict,attempts:int=5,missing_ok:bool=False) -> dict:
    '''Runs a GraphQL query. GraphQL reports a used-up rate limit with status 200, which PyGithub's GithubRetry does not
    see, so the waits GitHub asks for are made here (see `_rate_limit_wait`) and do not count as attempts. The query also
    waits for the reset when fewer than 100 points remain. Server errors and lost connections are repeated by the
    client's GithubRetry (see RETRY_BACKOFF). An answer with errors but no data, such as GraphQL's report of a query
    stopped after 10 s, is repeated after 10 s, 30 s, 90 s and 270 s. With `missing_ok`, an answer whose only errors
    are objects that GraphQL cannot find (deleted since they were listed) or may not show (such as an item of a private
    repository), given as null, is returned. A query that
    exceeds GraphQL's resource limits raises `_TooLarge` at once, so that the caller can ask for less.'''

    failures = waits = 0
    while True:
        try:
            headers,body = requester.requestJsonAndCheck("POST",requester.graphql_url,input={"query":query,"variables":variables})
        except GithubException as e:
            if not (isinstance(e,RateLimitExceededException) or e.status == 429):   # a rate limit that GithubRetry did not wait out
                raise
            headers,body = e.headers or {},{'errors':[{'type':'RATE_LIMITED'}]}
        body = body or {}
        errors = body.get('errors') or []
        if any(e.get('type') == 'RATE_LIMITED' for e in errors) or Requester.isRateLimitError(body.get('message')):
            if waits == RATE_LIMIT_WAITS:
                raise GraphQLError(f"GraphQL rate limit still exceeded after {waits} waits")
            time.sleep(_rate_limit_wait(headers,waits))
            waits += 1
            continue
        scopes = [e for e in errors if e.get('type') == 'INSUFFICIENT_SCOPES']
        if scopes:
            raise _InsufficientScopes(scopes,query)
        if any(e.get('type') == 'RESOURCE_LIMITS_EXCEEDED' or (e.get('message') or '').startswith('Resource limits') for e in errors):
            raise _TooLarge(errors[0].get('message'))
        if missing_ok and body.get('data') and all(e.get('type') in ('NOT_FOUND','FORBIDDEN') for e in errors):
            errors = []
        if errors or not body.get('data'):
            # a query that GraphQL rejects (an error with a code, such as a field it does not know) fails again
            if failures == attempts - 1 or any((e.get('extensions') or {}).get('code') for e in errors):
                raise GraphQLError(f"GraphQL errors: {errors[:3]}")
            time.sleep(10 * 3 ** failures)
            failures += 1
            continue
        limit = body['data'].get('rateLimit') or {}
        if limit.get('remaining') is not None and limit['remaining'] < 100:
            reset = datetime.fromisoformat(limit['resetAt'].replace('Z','+00:00'))
            time.sleep(max(0,(reset - datetime.now(timezone.utc)).total_seconds()) + 5)
        return body['data']


def _rate_limit_wait(headers:dict,waits:int) -> float:
    '''Seconds to wait after a rate-limit error, as GitHub's documentation asks: the seconds in `retry-after`, or until
    the time in `x-ratelimit-reset` when `x-ratelimit-remaining` is 0, and otherwise one minute, doubled at every
    further wait for the same query.'''

    if str(headers.get('retry-after','')).isdigit():
        return int(headers['retry-after'])
    if headers.get('x-ratelimit-remaining') == '0' and str(headers.get('x-ratelimit-reset','')).isdigit():
        return max(0,int(headers['x-ratelimit-reset']) - time.time()) + 1
    return 60 * 2 ** waits


class _Timeline(list):
    '''Timeline events of one item, fetched before the item is mapped. If fetching stopped with an error,
    iterating yields the events received before the error and then raises it: at the same point of the mapping
    as when the pages are fetched while mapping, where the item is skipped. `received` gives the events without the
    error.'''
    error = None

    def __iter__(self):
        yield from super().__iter__()
        if self.error is not None:
            raise self.error

    def received(self) -> list:
        return list(super().__iter__())


def _fetch_timeline(get_events,issue) -> _Timeline:
    '''Reads all pages of `get_events(issue)` (see `_get_events`) into a `_Timeline`.'''

    timeline = _Timeline()
    try:
        for event in get_events(issue):
            timeline.append(event)
    except Exception as e:  # raised again while the item is mapped, where it skips the item as before
        timeline.error = e
    return timeline


# The accounts that first appear in a batch of items are looked up together, see `_register_accounts`.
# Keys of the issue payload and of timeline events that hold accounts the mapper turns into `user` objects:
_ISSUE_ACCOUNT_KEYS = ('user',)
_EVENT_ACCOUNT_KEYS = ('actor', 'user', 'assignee', 'requested_reviewer')

# Profile fields the mapper reads (`_new_user_attributes`). The account summary embedded in issues and timeline
# events carries the same `id`, `login`, `html_url` and `type` as `GET /user/{id}`. Only `created_at` is missing.
_PROFILE_FIELDS = ('id', 'login', 'html_url', 'type')
_CREATED_AT_QUERY = """query($ids: [ID!]!) { nodes(ids: $ids) { __typename
  ... on User { databaseId createdAt } ... on Bot { databaseId createdAt }
  ... on Organization { databaseId createdAt } ... on Mannequin { databaseId createdAt } } }"""
_NODES_PER_QUERY = 100   # GraphQL `nodes(ids:)` accepts at most 100 ids

_profiles = {}        # user id -> profile with the REST field names, found in a batch lookup
_pending = {}         # user id -> account summary, waiting for the next batch lookup
_looked_up = set()    # user ids already sent to GraphQL


def _reset_profile_cache() -> None:
    '''Forgets the accounts of a previous extraction in the same Python process.'''
    _profiles.clear()
    _pending.clear()
    _looked_up.clear()


def _register_accounts(issue_data:dict,timeline) -> None:
    '''Remembers the accounts in a fetched item for the next batch lookup (sends no request).'''

    candidates = [issue_data.get(key) for key in _ISSUE_ACCOUNT_KEYS]
    candidates += [event.raw_data.get(key) for event in timeline for key in _EVENT_ACCOUNT_KEYS]
    # authors of the item that made a cross-reference and of the items that event details refer to (user objects)
    candidates += [((event.raw_data.get('source') or {}).get('issue') or {}).get('user') for event in timeline]
    candidates += [(details.get(key) or {}).get('user') for event in timeline for details in [event.raw_data.get('details') or {}]
                   for key in ('target','closer','duplicate_of')]
    for account in candidates:
        if (isinstance(account, dict) and account.get('id') is not None and account.get('node_id')
                and account['id'] not in _looked_up):
            _pending.setdefault(account['id'], account)


def _lookup_pending_profiles(github_access_token:str) -> None:
    '''Looks up `created_at` of all registered accounts: one GraphQL request (`nodes`, 1 point of the separate
    GraphQL rate limit) per 100 accounts instead of one `GET /user/{id}` per account. An account is kept only when
    GraphQL returns it with the same database id and type as the REST summary. Everything else (deleted or
    suspended accounts, a failed request) is left to the REST lookup in `_get_user_data`. When GitHub
    could not be reached (after the repeats, see RETRY_BACKOFF), the later batches are not sent: their accounts are left
    to the REST lookup too, or looked up with the next items in which they appear.'''

    accounts = list(_pending.values())
    _pending.clear()
    for start in range(0, len(accounts), _NODES_PER_QUERY):
        batch = accounts[start:start + _NODES_PER_QUERY]
        _looked_up.update(account['id'] for account in batch)
        try:
            requester = _github_client(github_access_token).requester
            _, data = requester.requestJsonAndCheck(
                "POST", requester.graphql_url,
                input={"query": _CREATED_AT_QUERY, "variables": {"ids": [account['node_id'] for account in batch]}})
            nodes = ((data or {}).get('data') or {}).get('nodes') or []
        except ADDITION_ERRORS as e:
            if _unavailable(e):
                break
            continue
        for account, node in zip(batch, nodes):
            if (isinstance(node, dict) and node.get('databaseId') == account['id']
                    and node.get('__typename') == account.get('type') and node.get('createdAt')):
                profile = {field: account.get(field) for field in _PROFILE_FIELDS}
                profile['created_at'] = node['createdAt']
                _profiles[account['id']] = profile


def _get_user_data(user_id,github_access_token:str):
    '''Returns the profile of a user account, or None if the account no longer exists
    (deleted or suspended accounts still appear on timelines but return 404 on `/user/{id}`).
    An account registered by `_register_accounts` is first looked up in a batch with the other registered ones.'''

    if user_id in _pending:
        _lookup_pending_profiles(github_access_token)
    profile = _profiles.get(user_id)
    if profile is not None:
        return profile

    g = _github_client(github_access_token)
    try:
        user = g.get_user_by_id(user_id)
        user_data = user.raw_data
    except UnknownObjectException:
        return None

    return user_data


# ---------- what REST payloads lack, added per batch of items ----------------------------------------------------------
# `_enrich_batch` adds to the payloads of a batch of fetched items, in place: the details of some timeline events, the
# commands in descriptions, comments and reviews as they were first written, and the diff of each pull request. It sends
# GraphQL queries, which count against GraphQL's own rate limit, not REST's.

_enrichment = {}   # counts of what was added, see `_reset_enrichment`


def _reset_enrichment() -> None:
    '''Forgets the counts of a previous extraction in the same Python process.'''
    _enrichment.clear()
    _enrichment.update(reviews_added={},events_with_details=Counter(),events_without_details=Counter(),
                       texts_edited=0,first_versions_unavailable=0,pull_requests_with_diff=0,files_capped={},
                       releases_without_commits=[],releases_capped={},items_without_additions={},review_lists_unavailable={},
                       refused_for_scope=[],branches_unavailable=None,releases_unavailable=None)


_reset_enrichment()


def _enrich_batch(repo,batch:list) -> None:
    '''Adds to the payloads of a batch of fetched items (`[(item payload, its timeline's payloads)]`), in place, what
    GitHub's REST payloads lack: the details of some timeline events (`_set_details`), the commands in descriptions,
    comments and reviews as they were first written (`_set_commands`) and the diff of each pull request (`_set_diffs`).
    If adding fails, the payloads are left without any of it and the counts in `_enrichment` as they were, and the
    error is raised.'''

    if not batch:
        return
    requester = repo._requester
    owner,name = urlparse(repo.url).path.split('/')[2:4]
    counts = copy.deepcopy(_enrichment)
    try:
        _set_details(requester,owner,name,batch)
        _set_commands(requester,batch)
        _set_diffs(requester,owner,name,[data for data,_ in batch if data.get('pull_request')])
    except Exception:
        _enrichment.clear()
        _enrichment.update(counts)
        for data,raws in batch:
            for payload in (data,*raws):
                for key in ('details','commands','diff'):
                    payload.pop(key,None)
        raise


def _grouped(requester,parts:list,size:int,query):
    '''Yields (part, answer) for every part. `query(group)` gives the text of one GraphQL query for a group of at most
    `size` parts, which asks for each part under the alias `p<i>`, i its place in the group. A group that exceeds
    GraphQL's resource limits is asked in halves. A part that GraphQL cannot find gets None.'''

    groups = [parts[i:i + size] for i in range(0,len(parts),size)]
    while groups:
        group = groups.pop(0)
        try:
            data = _graphql(requester,query(group),{},missing_ok=True)
        except _TooLarge:
            if len(group) == 1:
                raise
            groups[:0] = [group[:len(group) // 2],group[len(group) // 2:]]
            continue
        for i,part in enumerate(group):
            yield part,data.get(f'p{i}')


def _item_fields(*kinds) -> str:
    '''A GraphQL selection of an issue or pull request that an event refers to, for the GraphQL types `kinds`.'''
    fields = f'number url createdAt title state closedAt repository {{ nameWithOwner }} author {{ {_ACCOUNT} }}'
    return '__typename ' + ' '.join(f'... on {kind} {{ {fields}{" mergedAt" if kind == "PullRequest" else ""} }}' for kind in kinds)


_ANY_ITEM,_ISSUE,_PULL = _item_fields('Issue','PullRequest'),_item_fields('Issue'),_item_fields('PullRequest')
_PROJECT_FIELDS = 'project { number title url }'   # needs the token scope read:project
_PROJECT = f'{_PROJECT_FIELDS} wasAutomated'
_LINKED = f'subject {{ {_ANY_ITEM} }} source {{ {_ANY_ITEM} }}'
_DUPLICATE = f'canonical {{ {_ANY_ITEM} }} duplicate {{ {_ANY_ITEM} }}'
# Timeline events whose REST form lacks what they refer to: REST event -> (GraphQL type, the fields asked for)
DETAILED_EVENTS = {
    'project_v2_item_status_changed': ('ProjectV2ItemStatusChangedEvent',f'{_PROJECT} previousStatus status'),
    'added_to_project_v2': ('AddedToProjectV2Event',_PROJECT),
    'removed_from_project_v2': ('RemovedFromProjectV2Event',_PROJECT),
    'converted_from_draft': ('ConvertedFromDraftEvent',_PROJECT),
    'connected': ('ConnectedEvent',_LINKED),
    'disconnected': ('DisconnectedEvent',_LINKED),
    'sub_issue_added': ('SubIssueAddedEvent',f'subIssue {{ {_ISSUE} }}'),
    'sub_issue_removed': ('SubIssueRemovedEvent',f'subIssue {{ {_ISSUE} }}'),
    'parent_issue_added': ('ParentIssueAddedEvent',f'parent {{ {_ISSUE} }}'),
    'parent_issue_removed': ('ParentIssueRemovedEvent',f'parent {{ {_ISSUE} }}'),
    'blocked_by_added': ('BlockedByAddedEvent',f'blockingIssue {{ {_ISSUE} }}'),
    'blocked_by_removed': ('BlockedByRemovedEvent',f'blockingIssue {{ {_ISSUE} }}'),
    'blocking_added': ('BlockingAddedEvent',f'blockedIssue {{ {_ISSUE} }}'),
    'blocking_removed': ('BlockingRemovedEvent',f'blockedIssue {{ {_ISSUE} }}'),
    'marked_as_duplicate': ('MarkedAsDuplicateEvent',_DUPLICATE),
    'unmarked_as_duplicate': ('UnmarkedAsDuplicateEvent',_DUPLICATE),
    'issue_type_added': ('IssueTypeAddedEvent','issueType { name }'),
    'issue_type_removed': ('IssueTypeRemovedEvent','issueType { name }'),
    'issue_type_changed': ('IssueTypeChangedEvent','issueType { name } prevIssueType { name }'),
    'closed': ('ClosedEvent',f'closer {{ {_PULL} }} duplicateOf {{ {_ANY_ITEM} }}'),
    'base_ref_changed': ('BaseRefChangedEvent','previousRefName currentRefName'),
    'automatic_base_change_succeeded': ('AutomaticBaseChangeSucceededEvent','oldBase newBase'),
}
_ISSUE_ONLY = ('closed',)   # a pull request's closing has no closer: it is closed by its merge or by hand
_PULL_REQUEST_ONLY = ('base_ref_changed','automatic_base_change_succeeded')
# The item that an event refers to: REST event -> (GraphQL field, qualifier of the link)
TARGETS = {'sub_issue_added':('subIssue','sub_issue'),'sub_issue_removed':('subIssue','sub_issue'),
           'parent_issue_added':('parent','parent'),'parent_issue_removed':('parent','parent'),
           'blocked_by_added':('blockingIssue','blocked_by'),'blocked_by_removed':('blockingIssue','blocked_by'),
           'blocking_added':('blockedIssue','blocking'),'blocking_removed':('blockedIssue','blocking')}
DETAIL_BATCH = 10   # items per query


def _enum_name(graphql_type:str) -> str:
    return re.sub(r'(?<=[a-z0-9])(?=[A-Z])','_',graphql_type).upper()


def _detailed(kind:str,raw:dict) -> bool:
    '''Whether GraphQL has details for this timeline payload of an item of GraphQL type `kind`.'''
    event = raw.get('event')
    return (event in DETAILED_EVENTS and bool(raw.get('node_id')) and not (kind == 'PullRequest' and event in _ISSUE_ONLY)
            and not (kind == 'Issue' and event in _PULL_REQUEST_ONLY))


def _set_details(requester,owner:str,name:str,batch:list) -> None:
    '''Sets `details` (see `_details`) on the timeline payloads of DETAILED_EVENTS, from GraphQL's timeline of each item
    filtered by these types and matched by node id, for up to DETAIL_BATCH items per query. Each item asks for as many
    events as REST lists (GraphQL counts points by the number asked for), and for more page by page (see
    `_next_cursor`). A type that GraphQL's timeline of the item's kind lacks is not asked for.
    `_enrichment['events_without_details']` counts the events that GraphQL did not give. A token without the scope
    read:project may not read board events or their project (see `_refused_for_scope`): what GraphQL refuses is left
    out for the rest of the extraction, and `_enrichment['refused_for_scope']` names it.'''

    def wanted():
        refused = set(_enrichment['refused_for_scope'])
        items = []
        for data,raws in batch:
            kind = 'PullRequest' if data.get('pull_request') else 'Issue'
            available = {graphql_type for _,graphql_type in _types_of(requester,kind)} - refused
            listed = [raw for raw in raws if _detailed(kind,raw) and DETAILED_EVENTS[raw['event']][0] in available]
            if listed:
                items.append((data['number'],kind,sorted({DETAILED_EVENTS[raw['event']][0] for raw in listed}),min(100,len(listed)),None))
        return items

    def query(group):
        # one line per item, per type asked for and per fragment, so that GraphQL's location of a refused field tells
        # what it belongs to (see `_refused_for_scope`)
        without_project = 'project' in _enrichment['refused_for_scope']
        parts = []
        for i,(number,kind,types,first,cursor) in enumerate(group):
            after = f', after: {json.dumps(cursor)}' if cursor else ''
            fragments = '\n'.join(f'... on {t} {{ id {fields.replace(_PROJECT_FIELDS,"") if without_project else fields} }}'
                                  for t,fields in DETAILED_EVENTS.values() if t in types)
            item_types = ',\n'.join(map(_enum_name,types))
            parts.append(f'p{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ issueOrPullRequest(number: {number}) {{ '
                         f'... on {kind} {{ timelineItems(first: {first}{after}, itemTypes: [\n{item_types}\n]) {{ '
                         f'totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ __typename\n{fragments}\n}} }} }} }} }}')
        return 'query { rateLimit { remaining resetAt }\n' + '\n'.join(parts) + '\n}'

    while True:
        try:
            nodes = _detail_nodes(requester,wanted(),query)
            break
        except _InsufficientScopes as e:
            refused = _refused_for_scope(e)
            if refused is None or refused <= set(_enrichment['refused_for_scope']):
                raise
            _enrichment['refused_for_scope'] += sorted(refused - set(_enrichment['refused_for_scope']))
    for data,raws in batch:
        kind = 'PullRequest' if data.get('pull_request') else 'Issue'
        for raw in raws:
            if not _detailed(kind,raw):
                continue
            node = nodes.get(raw['node_id'])
            if node is None:
                _enrichment['events_without_details'][raw['event']] += 1
                continue
            raw['details'] = _details(raw['event'],node,data['number'],f"{owner}/{name}")
            _enrichment['events_with_details'][raw['event']] += 1


def _refused_for_scope(e:_InsufficientScopes):
    '''What a refusal of `_set_details`'s query (see `_InsufficientScopes`) is about, from the line and column of each
    refused field: 'project' for a field in the project of a board event (`_PROJECT_FIELDS`), else the GraphQL type of
    the event type whose line it is on (its fragment, or its value in `itemTypes`). None if a refused field is on
    another line, so that it is about something else.'''

    lines = e.query.split('\n')
    types = {_enum_name(graphql_type):graphql_type for graphql_type,_ in DETAILED_EVENTS.values()}
    refused = set()
    for line,column in e.locations:
        text = lines[line - 1] if line and 0 < line <= len(lines) else ''
        fragment = re.match(r'\.\.\. on (\w+) \{',text)
        project = text.find(_PROJECT_FIELDS)
        if fragment and fragment.group(1) in types.values():
            refused.add('project' if project >= 0 and project < (column or 0) <= project + len(_PROJECT_FIELDS)
                        else fragment.group(1))
        elif text.rstrip(',') in types:
            refused.add(types[text.rstrip(',')])
        else:
            return None
    return refused or None


def _detail_nodes(requester,wanted:list,query) -> dict:
    '''Node id -> GraphQL node of the timeline events asked for in `wanted` ((number, kind, types, first, cursor) per
    item), page by page (see `_set_details`).'''

    nodes,received = {},Counter()
    while wanted:
        later = []
        for (number,kind,types,_,_),answer in _grouped(requester,wanted,DETAIL_BATCH,query):
            connection = ((answer or {}).get('issueOrPullRequest') or {}).get('timelineItems') or {}
            nodes.update((node['id'],node) for node in connection.get('nodes') or [] if node and node.get('id'))
            received[number] += len(connection.get('nodes') or [])
            cursor = _next_cursor(connection,received[number])
            if cursor is not None:
                later.append((number,kind,types,100,cursor))
        wanted = later
    return nodes


def _rest_item(node):
    '''An issue or pull request from GraphQL (selected with `_item_fields`) in the shape of the `source.issue` of a REST
    cross-reference, or None.'''
    if not node or node.get('__typename') not in ('Issue','PullRequest'):
        return None
    item = {'html_url':node.get('url'),'number':node.get('number'),'title':node.get('title'),
            'state':'open' if node.get('state') == 'OPEN' else 'closed','created_at':node.get('createdAt'),
            'closed_at':node.get('closedAt'),'repository':{'full_name':(node.get('repository') or {}).get('nameWithOwner')},
            'user':_rest_account(node.get('author'))}
    if node['__typename'] == 'PullRequest':
        item['pull_request'] = {'merged_at':node.get('mergedAt')}
    return item


def _details(event:str,node:dict,number:int,repository:str) -> dict:
    '''What GraphQL gives about a timeline event of item `number` of `repository` (owner/name), in plain keys: `project`
    (number, title, url) and `automated` (a project's automation made the change) for board events, `status_from` and
    `status_to` for a status change, `target` (the other item, see `_rest_item`) with the `qualifier` of the link for
    links between items, `closer` (the pull request that closed an issue) and `duplicate_of` for a closing, `issue_type`
    and `issue_type_from`, and `base_from` and `base_to` for a changed target branch. What GraphQL no longer gives, such
    as a deleted project or item, is left out.'''

    details = {}
    if 'wasAutomated' in node:
        details['automated'] = node['wasAutomated']
        if node.get('project'):
            details['project'] = {key:node['project'].get(key) for key in ('number','title','url')}
    if event == 'project_v2_item_status_changed':
        details['status_from'],details['status_to'] = node.get('previousStatus') or None,node.get('status') or None
    is_self = lambda item: bool(item) and item.get('number') == number and \
        ((item.get('repository') or {}).get('nameWithOwner') or '').lower() == repository.lower()
    if event in ('connected','disconnected'):
        other = node.get('source') if is_self(node.get('subject')) else node.get('subject')
        details['target'],details['qualifier'] = _rest_item(other),'linked'
    elif event in ('marked_as_duplicate','unmarked_as_duplicate'):
        if is_self(node.get('duplicate')):
            details['target'],details['qualifier'] = _rest_item(node.get('canonical')),'canonical'
        else:
            details['target'],details['qualifier'] = _rest_item(node.get('duplicate')),'duplicate'
    elif event in TARGETS:
        field,details['qualifier'] = TARGETS[event]
        details['target'] = _rest_item(node.get(field))
    elif event == 'closed':
        details['closer'],details['duplicate_of'] = _rest_item(node.get('closer')),_rest_item(node.get('duplicateOf'))
    elif event.startswith('issue_type'):
        details['issue_type'] = (node.get('issueType') or {}).get('name')
        details['issue_type_from'] = (node.get('prevIssueType') or {}).get('name')
    elif event == 'base_ref_changed':
        details['base_from'],details['base_to'] = node.get('previousRefName'),node.get('currentRefName')
    elif event == 'automatic_base_change_succeeded':
        details['base_from'],details['base_to'] = node.get('oldBase'),node.get('newBase')
    if details.get('target') is None:
        details.pop('qualifier',None)
    return {key:value for key,value in details.items() if value is not None}


# Commands, written as Prow reads them: a line that starts with /word, outside HTML comments, such as `/lgtm` or
# `/assign @someone`. A command line is kept as written, cut at COMMAND_CHARS characters.
COMMAND = re.compile(r'/[A-Za-z][A-Za-z0-9-]*(?:\s.*)?')
_HTML_COMMENT = re.compile(r'<!--.*?-->',re.S)
COMMAND_CHARS = 100
TEXT_BATCH = 50   # texts per query
_UNAVAILABLE = object()   # a first version that GitHub no longer has


def _commands(text) -> list:
    '''The command lines of a text.'''
    lines = (line.rstrip() for line in _HTML_COMMENT.sub('',text or '').splitlines())
    return [line[:COMMAND_CHARS] for line in lines if COMMAND.fullmatch(line)]


def _texts(batch:list):
    '''(payload, node id, the text now, whether it may have been edited) of each description, comment and review of a
    batch. REST gives no time of the last edit of a description, so every description is looked up. A comment or a
    review from the timeline was edited if its `updated_at` differs from its time (as GraphQL's `lastEditedAt` showed
    for 110 comments). A review from the review list has no `updated_at`, and only one with a text can have been edited
    (a reply in a review thread has none).'''

    for data,raws in batch:
        yield data,data.get('node_id'),data.get('body'),True
        for raw in raws:
            if raw.get('event') == 'commented':
                yield raw,raw.get('node_id'),raw.get('body'),raw.get('updated_at') != raw.get('created_at')
            elif raw.get('event') == 'reviewed':
                edited = raw['updated_at'] != raw.get('submitted_at') if raw.get('updated_at') else bool(raw.get('body'))
                yield raw,raw.get('node_id'),raw.get('body'),edited


def _set_commands(requester,batch:list) -> None:
    '''Sets `commands` (see `_commands`) on the payloads of descriptions, comments and reviews, from each text as it was
    first written, so that a command added by a later edit is not shown at the time of the text. A text whose first
    version GitHub no longer has gets no commands, counted in `_enrichment['first_versions_unavailable']`.'''

    texts = list(_texts(batch))
    first = _first_versions(requester,[node for _,node,_,edited in texts if edited and node])
    for payload,node,now,edited in texts:
        version = first.get(node) if edited and node else None
        if version is _UNAVAILABLE:
            _enrichment['first_versions_unavailable'] += 1
            continue
        _enrichment['texts_edited'] += version is not None and version != now
        lines = _commands(now if version is None else version)
        if lines:
            payload['commands'] = lines


def _first_versions(requester,node_ids:list) -> dict:
    '''Node id -> None when the text (a description, comment or review) was never edited, so that it is as it is now,
    its first version from GitHub's edit history (the oldest entry, when the history holds the one made at the text's
    creation), or _UNAVAILABLE when the history no longer holds that version or the text is gone.'''

    query = lambda group: 'query { rateLimit { remaining resetAt } ' + ' '.join(
        f'p{i}: node(id: {json.dumps(node_id)}) {{ ... on Comment {{ lastEditedAt includesCreatedEdit '
        f'userContentEdits(last: 1) {{ nodes {{ diff }} }} }} }}' for i,node_id in enumerate(group)) + ' }'
    found = {}
    for node_id,node in _grouped(requester,node_ids,TEXT_BATCH,query):
        if not node:
            found[node_id] = _UNAVAILABLE
        elif not node.get('lastEditedAt'):
            found[node_id] = None
        else:
            edits = (node.get('userContentEdits') or {}).get('nodes') or []
            version = edits[0].get('diff') if edits and edits[0] and node.get('includesCreatedEdit') else None
            found[node_id] = _UNAVAILABLE if version is None else version
    return found


DIFF_BATCH = 20   # pull requests per query
DIFF_FILES = 30   # files asked for with a pull request's other values (most change few), the rest 100 per query


def _set_diffs(requester,owner:str,name:str,pulls:list) -> None:
    '''Sets `diff` on each pull request's payload: its additions, deletions, number of changed files and the paths of
    the changed files (GitHub lists at most 3,000 of them), from GraphQL, at extraction: the final diff of a closed pull
    request, the current one of an open one. `_enrichment['files_capped']` gives the pull requests with more changed
    files than listed.'''

    def query(group):
        parts = []
        for i,(data,cursor) in enumerate(group):
            after = f', after: {json.dumps(cursor)}' if cursor else ''
            parts.append(f'p{i}: repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ pullRequest(number: {data["number"]}) {{ '
                         f'additions deletions changedFiles files(first: {100 if cursor else DIFF_FILES}{after}) {{ '
                         f'pageInfo {{ hasNextPage endCursor }} nodes {{ path }} }} }} }}')
        return 'query { rateLimit { remaining resetAt } ' + ' '.join(parts) + ' }'

    for data in pulls:   # from a failed earlier attempt
        data.pop('diff',None)
    wanted = [(data,None) for data in pulls]
    while wanted:
        later = []
        for (data,_),answer in _grouped(requester,wanted,DIFF_BATCH,query):
            pull = (answer or {}).get('pullRequest')
            if not pull:
                continue
            if 'diff' not in data:
                data['diff'] = {'additions':pull.get('additions'),'deletions':pull.get('deletions'),
                                'changed_files':pull.get('changedFiles'),'files':[]}
                _enrichment['pull_requests_with_diff'] += 1
            files = pull.get('files') or {}
            data['diff']['files'] += [node['path'] for node in files.get('nodes') or [] if node]
            if (files.get('pageInfo') or {}).get('hasNextPage'):
                later.append((data,files['pageInfo']['endCursor']))
        wanted = later
    for data in pulls:
        diff = data.get('diff')
        if diff and (diff['changed_files'] or 0) > len(diff['files']):
            _enrichment['files_capped'][data['number']] = diff['changed_files']


def _get_releases(repo,merged_since) -> list:
    '''Every published release of the repository (drafts, which only maintainers see, are passed over), oldest first:
    id, tag, publication time, address, whether it is a prerelease (such as an alpha or a release candidate), and the
    commits that it adds to an earlier release: those of the comparison of the earlier release's tag with its own
    (`GET /repos/{owner}/{repo}/compare/{earlier}...{tag}`, 100 commits per request), every commit that its tag reaches
    and the earlier tag does not. The comparison of a prerelease starts from the release published just before it, that
    of a full release from the full release published before it, or from the first release when there is none. The
    earliest release that lists a commit is thus the first release that contains it, and the earliest full release that
    lists it the first full release that contains it: an earlier release does not reach it, and a release that does
    lists it unless the release that its comparison starts from reaches it, which is then the earlier one. The first
    release, and a release whose comparison GitHub refuses (a tag deleted since), list no commits (None, listed in
    `_enrichment['releases_without_commits']`). GitHub lists at most 10,000 commits of a comparison, the newest, and
    gives their full number in `ahead_by`: a release whose comparison has more keeps the listed ones and is listed in
    `_enrichment['releases_capped']` (tag: listed and full number).

    Only the releases published at or after `merged_since` (the time of the earliest merge extracted, None when no merge
    was) are compared, so that an extraction of recent items compares only recent releases. An earlier release lists no
    commits (None, not listed as without commits): it was published before every merge, so that it gives none an event
    (see map_data._map_releases), and the comparisons of later releases can still start from its tag.'''

    requester = repo._requester
    listed,url,parameters = [],f"{repo.url}/releases",{"per_page":100}
    while url:
        headers,page = requester.requestJsonAndCheck("GET",url,parameters=parameters)
        listed += [release for release in page or [] if not release.get('draft') and release.get('published_at')]
        url,parameters = _next_page(headers),None
    listed.sort(key=lambda release: (release['published_at'],release['id']))
    releases,last_full,without,capped = [],None,[],{}   # stored when every comparison is read
    for i,release in enumerate(listed):
        prerelease = bool(release.get('prerelease'))
        earlier = (listed[i - 1] if prerelease else last_full or listed[0]) if i else None
        if not prerelease:
            last_full = release
        commits = None
        compared = merged_since is not None and _parse_time(release['published_at']) >= merged_since
        if compared and earlier is not None:
            commits,url,parameters = [],f"{repo.url}/compare/{quote(earlier['tag_name'],safe='')}...{quote(release['tag_name'],safe='')}",{"per_page":100}
            ahead = 0
            try:
                while url:
                    headers,page = requester.requestJsonAndCheck("GET",url,parameters=parameters)
                    commits += [commit['sha'] for commit in page.get('commits') or []]
                    ahead = max(ahead,page.get('ahead_by') or 0)
                    url,parameters = _next_page(headers),None
            except GithubException as e:
                if e.status not in (404,422):
                    raise
                commits = None
            if commits is not None and len(commits) < ahead:
                capped[release['tag_name']] = f"{len(commits)} of {ahead} commits listed"
        if compared and commits is None:
            without.append(release['tag_name'])
        releases.append({'id':release['id'],'tag_name':release['tag_name'],'published_at':release['published_at'],
                         'html_url':release.get('html_url'),'prerelease':prerelease,'commits':commits})
    _enrichment['releases_without_commits'],_enrichment['releases_capped'] = without,capped
    return releases
