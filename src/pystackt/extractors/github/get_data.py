from functools import lru_cache

from github import Github
from github import Auth
from github.GithubException import UnknownObjectException

# GitHub's maximum page size for list endpoints. PyGithub defaults to 30, which triples the number of
# requests for the issue listing and for every timeline longer than 30 events. Pages are still returned
# in server order, so the data are identical.
PER_PAGE = 100

# PyGithub (since 2.1) sleeps until 0.25 s have passed since the end of the previous request, before every request.
# The extractor only reads (GET) and sends one request at a time, which is what GitHub's guidance asks for;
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
    If num_isses is None, then all issues are returned.'''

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

    return issues,issue_count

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

def _get_user_data(user_id,github_access_token:str):
    '''Returns the profile of a user account, or None if the account no longer exists
    (deleted or suspended accounts still appear on timelines but return 404 on `/user/{id}`).'''

    g = _github_client(github_access_token)
    try:
        user = g.get_user_by_id(user_id)
        user_data = user.raw_data
    except UnknownObjectException:
        return None

    return user_data
