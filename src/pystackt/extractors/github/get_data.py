from functools import lru_cache
from urllib.parse import urlparse

from github import Github
from github import Auth
from github.GithubException import GithubException, UnknownObjectException

# GitHub's maximum page size for list endpoints. PyGithub defaults to 30, which triples the number of
# requests for the issue listing and for every timeline longer than 30 events. Pages are still returned
# in server order, so the data are identical.
PER_PAGE = 100

# PyGithub (since 2.1) sleeps until 0.25 s have passed since the end of the previous request, before every request.
# The extractor only reads (GET) and sends one request at a time, which is what GitHub's guidance asks for, and
# GitHub asks for a pause only between POST, PATCH, PUT and DELETE requests. The pause therefore only adds
# about 0.25 s to every request. Rate-limit responses are still handled by PyGithub's GithubRetry.
SECONDS_BETWEEN_REQUESTS = None


@lru_cache(maxsize=None)
def _github_client(github_access_token:str) -> Github:
    '''Returns one PyGithub client per access token. Re-using the client avoids setting up a new
    connection for every user lookup and keeps a single view of the rate limit.
    The client is lazy: `get_repo` returns the repository without fetching it (`GET /repos/{owner}/{repo}`),
    because only its URL is used. A user profile is still fetched when its `raw_data` is read.'''

    auth = Auth.Token(github_access_token)
    return Github(auth=auth, per_page=PER_PAGE, seconds_between_requests=SECONDS_BETWEEN_REQUESTS, lazy=True)


def _connect_to_github_repo(github_access_token:str,repo_owner:str,repo_name:str):
    '''Creates a connection to a Github repository defined by repo_owner/repo_name,
    using the github_access_token. The repository is not fetched: a wrong name or a missing permission
    shows up as a 404 on the first issue listing request instead.'''

    g = _github_client(github_access_token)
    repo = g.get_repo(f"{repo_owner}/{repo_name}")

    return repo

def _get_issues(repo,max_issues:int=10,only_closed:bool=True):
    '''Get the last (order by creation date) `num_issues` issues from
    the given Github repository. By default the last 10 closed issues are returned.
    If num_isses is None, then all issues are returned. Issues that the listing skips are added at the end
    (see `_with_unlisted`).'''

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

    return _with_unlisted(repo,issues,max_issues is None,only_closed),issue_count


def _with_unlisted(repo,listing,everything:bool,only_closed:bool):
    '''Yields the listed issues, then those the listing skipped: GitHub's listing leaves out a few issues that
    `GET /issues/{number}` returns. Every number below the newest listed one (or, for a partial listing, between the
    oldest and the newest) that the listing did not return is requested once. Numbers without an issue of this
    repository are passed over: deleted issues (404, 410), discussions (404) and issues transferred to another
    repository. For a transferred issue GitHub answers with a redirect: PyGithub follows one to a full address, and the
    repository check below passes the issue over, but refuses one to a relative location with a RuntimeError.'''

    seen = set()
    for issue in listing:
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
            if e.status in (404, 410):
                continue
            raise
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

def _get_events(issue):

    events = issue.get_timeline()

    return events


class _Timeline(list):
    '''Timeline events of one item, fetched before the item is mapped. If fetching stopped with an error,
    iterating yields the events received before the error and then raises it: at the same point of the mapping
    as when the pages are fetched while mapping.'''
    error = None

    def __iter__(self):
        yield from super().__iter__()
        if self.error is not None:
            raise self.error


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
