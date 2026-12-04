import base64
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import re
import time
from types import SimpleNamespace
from urllib.parse import urlparse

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
    The client is lazy: `get_repo` returns the repository without fetching it (`GET /repos/{owner}/{repo}`),
    because only its URL is used. A user profile is still fetched when its `raw_data` is read.'''

    auth = Auth.Token(github_access_token)
    client = Github(auth=auth, per_page=PER_PAGE, seconds_between_requests=SECONDS_BETWEEN_REQUESTS, lazy=True,
                    retry=_Retry(total=RETRY_TOTAL,backoff_factor=RETRY_BACKOFF))
    # PyGithub sets the connection class per requester when the client is made (a private attribute, as `_rawData`),
    # and creates the first connection at the first request, so this client alone uses `_RepeatingConnection`
    client.requester._Requester__connectionClass = _RepeatingConnection
    return client


def _connect_to_github_repo(github_access_token:str,repo_owner:str,repo_name:str):
    '''Creates a connection to a Github repository defined by repo_owner/repo_name,
    using the github_access_token. The repository is not fetched: a wrong name or a missing permission
    shows up as a 404 on the first issue listing request instead.'''

    g = _github_client(github_access_token)
    repo = g.get_repo(f"{repo_owner}/{repo_name}")

    return repo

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
    estimated_num_issues = int(issues[0].number) # works because sorted desc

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
    requested once. With `only_closed`, these include the open issues, which are then passed over. Numbers without an
    issue of this repository are passed over too: deleted issues (404, 410), discussions (404) and issues transferred
    to another repository. For a transferred issue GitHub answers with a redirect: PyGithub follows one to a full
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
    for number in range(max(seen) - 1, 0 if everything else min(seen), -1):
        if number in seen:
            continue
        issue = repo.get_issue(number)
        try:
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

def _get_pull_heads(repo) -> dict:
    """Pull request number -> head branch, head repository, opening and closing time, from the pull request listing
    (one request per 100 pull requests, since the listing payload is read instead of one request per pull request)."""

    heads = {}
    for pull in repo.get_pulls(state="all",sort="created",direction="asc"):
        data = _get_issue_data(pull)
        head = data.get("head") or {}
        heads[data["number"]] = {"head_ref":head.get("ref"),"head_repo":(head.get("repo") or {}).get("full_name"),
                                 "created_at":data.get("created_at"),"closed_at":data.get("closed_at")}
    return heads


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
    on listed issue events (see `_complete_timeline`) and from the comparison of base and head when it lists 250 commits
    (see `_complete_commits`), and with a closing that GitHub lacks (see `_with_closing`).'''

    events = list(_one_event_per_comment(issue.get_timeline()))
    if sum(event.raw_data.get('event') not in LISTED_IN_FULL for event in events) >= COMPLETE_FROM:
        events = _complete_timeline(issue,events)
    if sum(event.raw_data.get('event') == 'committed' for event in events) >= COMMITS_LISTED:
        events = _complete_commits(issue,events)
    return _with_closing(_get_issue_data(issue),events)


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
                       commits_unmatched={})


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
    _completion['items_checked'] += 1

    nodes = _timeline_nodes(requester,kind,owner,name,number)
    listed = {event.raw_data['node_id']:event.raw_data for event in events if event.raw_data.get('node_id')}
    in_graphql = {node['id'] for typed in nodes.values() for node in typed}
    rest_only = Counter(event.raw_data['event'] for event in events
                        if event.raw_data.get('event') not in LISTED_IN_FULL and event.raw_data.get('node_id') not in in_graphql)
    if rest_only:
        _completion['listed_by_rest_only'][number] = dict(rest_only)
    added = []
    for graphql_type,typed in nodes.items():
        if len(typed) >= EVENTS_LISTED:
            _completion['types_at_listing_limit'].setdefault(number,[]).append(graphql_type)
        missing = [node for node in typed if node['id'] not in listed]
        convert = graphql_type in FROM_GRAPHQL and all(
            _actor_and_time(listed[node['id']]) == _actor_and_time(_from_graphql(graphql_type,node))
            for node in typed if node['id'] in listed)
        for node in missing:
            event = _from_graphql(graphql_type,node) if convert else _issue_event(requester,owner,name,node['id'])
            if event is None:
                _completion['events_unavailable'].setdefault(number,[]).append(node['id'])
            else:
                added.append(event)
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

    pending = sorted(added,key=lambda e: e['created_at'])
    merged,j = [],0
    for event in events:
        raw = event.raw_data
        when = raw.get('submitted_at') if raw.get('event') == 'reviewed' else raw.get('created_at')
        if when is not None and raw.get('event') != 'committed':
            while j < len(pending) and pending[j]['created_at'] < when:
                merged.append(SimpleNamespace(raw_data=pending[j]))
                j += 1
        merged.append(event)
    merged.extend(SimpleNamespace(raw_data=e) for e in pending[j:])
    return merged


def _actor_and_time(event:dict) -> tuple:
    actor = event.get('actor') or {}
    return (event.get('event'),event.get('created_at'),*(actor.get(key) for key in ('id','login','html_url','type','node_id')))


def _from_graphql(graphql_type:str,node:dict) -> dict:
    '''A GraphQL event of a FROM_GRAPHQL type in the shape of a REST timeline event.'''
    account,actor = node.get('actor'),None   # REST, like GraphQL, gives these events of a deleted account no actor
    if account:
        login = account.get('login')
        if account.get('__typename') == 'Bot' and login and not login.endswith('[bot]'):
            login += '[bot]'   # REST's login of a GitHub App
        actor = {'id':account.get('databaseId'),'login':login,'html_url':account.get('url'),
                 'type':account.get('__typename'),'node_id':account.get('id')}
    return {'event':FROM_GRAPHQL[graphql_type],'node_id':node['id'],'created_at':node['createdAt'],'actor':actor,
            'completed_from':'graphql'}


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


def _timeline_nodes(requester,kind:str,owner:str,name:str,number:int) -> dict:
    '''Every issue event of one item from GraphQL, per GraphQL type: {type: [nodes]}, with the node id and the time, and
    the actor for the FROM_GRAPHQL types. One query asks for 100 events of every type at once, and the next queries
    continue only the types with more. A type that GraphQL refuses because the token lacks a scope (project V2 events
    and `ConvertedFromDraftEvent` need read:project) is left out for the rest of the extraction and reported in
    `_completion['types_unavailable']`.'''

    field = 'pullRequest' if kind == 'PullRequest' else 'issue'
    found = None
    while found is None:
        types = [t for t in _types_of(requester,kind) if t[1] not in _completion['types_unavailable']]
        found = {graphql_type:[] for _,graphql_type in types}
        cursors = dict.fromkeys(range(len(types)))
        while cursors:
            # one connection per line: GraphQL locates a refused field by its line
            connections = '\n'.join(f't{i}: timelineItems(first: 100, after: $c{i}, itemTypes: [{types[i][0]}]) '
                                    f'{{ pageInfo {{ hasNextPage endCursor }} nodes {{ __typename ... on {types[i][1]} '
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
                    raise RuntimeError(f"GraphQL refused fields that are not event types: {e}") from e
                _completion['types_unavailable'].update(types[int(match.group(1))][1] for match in refused)
                found = None
                break
            item = data['repository'][field]
            for i in list(cursors):   # a copy: finished types are removed
                connection = item[f't{i}']
                found[types[i][1]].extend(node for node in connection['nodes'] if node)
                if connection['pageInfo']['hasNextPage']:
                    cursors[i] = connection['pageInfo']['endCursor']
                else:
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


class _InsufficientScopes(Exception):
    '''GraphQL refused fields because the token lacks a scope: `lines` holds the line of each refused field in the
    query (None where GraphQL gave no location).'''
    def __init__(self,errors):
        self.lines = [location.get('line') for error in errors for location in error.get('locations') or [{}]]
        super().__init__(f"token lacks a scope, fields on lines {self.lines}: {errors[0].get('message')}")


def _graphql(requester,query:str,variables:dict,attempts:int=5) -> dict:
    '''Runs a GraphQL query. GraphQL reports a used-up rate limit with status 200, which PyGithub's GithubRetry does not
    see, so the waits GitHub asks for are made here (see `_rate_limit_wait`) and do not count as attempts. The query also
    waits for the reset when fewer than 100 points remain. Server errors and lost connections are repeated by the
    client's GithubRetry (see RETRY_BACKOFF). An answer with errors but no data, such as GraphQL's report of a query
    stopped after 10 s, is repeated after 10 s, 30 s, 90 s and 270 s.'''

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
                raise RuntimeError(f"GraphQL rate limit still exceeded after {waits} waits")
            time.sleep(_rate_limit_wait(headers,waits))
            waits += 1
            continue
        scopes = [e for e in errors if e.get('type') == 'INSUFFICIENT_SCOPES']
        if scopes:
            raise _InsufficientScopes(scopes)
        if errors or not body.get('data'):
            # a query that GraphQL rejects (an error with a code, such as a field it does not know) fails again
            if failures == attempts - 1 or any((e.get('extensions') or {}).get('code') for e in errors):
                raise RuntimeError(f"GraphQL errors: {errors[:3]}")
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
    # author of the item that made a cross-reference (becomes a user object)
    candidates += [((event.raw_data.get('source') or {}).get('issue') or {}).get('user') for event in timeline]
    for account in candidates:
        if (isinstance(account, dict) and account.get('id') is not None and account.get('node_id')
                and account['id'] not in _looked_up):
            _pending.setdefault(account['id'], account)


def _lookup_pending_profiles(github_access_token:str) -> None:
    '''Looks up `created_at` of all registered accounts: one GraphQL request (`nodes`, 1 point of the separate
    GraphQL rate limit) per 100 accounts instead of one `GET /user/{id}` per account. An account is kept only when
    GraphQL returns it with the same database id and type as the REST summary. Everything else (deleted or
    suspended accounts, a failed request, an older PyGithub) is left to the REST lookup in `_get_user_data`.'''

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
        except Exception:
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
