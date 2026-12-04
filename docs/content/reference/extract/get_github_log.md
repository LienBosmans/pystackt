# ⛏️🐙 `get_github_log`: Extracting object-centric event logs from GitHub

## 📝 Example
```python
from pystackt import *

get_github_log(
    GITHUB_ACCESS_TOKEN="insert_your_github_access_token_here",
    repo_owner="LienBosmans",
    repo_name="stack-t",
    max_issues=None,
    save_after_num_issues=1000,
    quack_db="./stackt.duckdb",
    schema="main",
    only_closed=True,
    push_records=False
)
```

| Parameter              | Type     | Description   |
|------------------------|----------|---------------|
| `GITHUB_ACCESS_TOKEN`  | `str`    | Personal GitHub personal access token for API authentication. |
| `repo_owner`           | `str`    | Owner of the GitHub repository from which to extract issue activity data. |
| `repo_name`            | `str`    | Name of the repository from which to extract issue activity data. |
| `max_issues`           | `int`    | Limits the number of issues to extract. If `None`, all issues are extracted (only the closed ones with `only_closed=True`). |
| `save_after_num_issues`| `int`    | Enables intermediate saving after processing this many issues. Prevents data loss from interruptions. Defaults to 5000. |
| `quack_db`             | `str`    | Path to the DuckDB file where data will be stored using the Stack’t relational schema. A new file is created if it doesn't exist yet. |
| `schema`               | `str`    | Name of the schema in the DuckDB database file where data will be written. If schema already exists, it will be cleared first. |
| `only_closed`          | `bool`   | If `True` (default), only issues and pull requests that are closed are extracted. If `False`, open ones are included too. |
| `push_records`         | `bool`   | If `True`, the updates of every pull request's branch are added as `pushed` events, from the repository activity list. Defaults to `False`. |

The function returns a summary: the issues skipped because of an error (number: message), with `push_records` the counts of the activity records and `pushed` events, and the completed timelines (see Long timelines). The completed timelines are counted when they are fetched, so the counts include an item that was skipped afterwards.


### Generating a GitHub Access Token (`GITHUB_ACCESS_TOKEN`)
To generate a GitHub access token, go to [GitHub Developer Settings](https://github.com/settings/tokens), click **"Generate new token (classic)"**, and proceed without selecting any scopes (leave all checkboxes unchecked), apart from `read:project` if project events of long timelines are needed (see [Long timelines](#long-timelines)). Copy the token and store it securely, as it won’t be shown again.

### GithHub Repository (`repo_owner`/`repo_name`)
These values are used to identify the GitHub repository from which the activity data will be extracted. You don't need to own or fork the repository. Permission to view the repository is sufficient, which is always the case for public repositories. If you want to extract data from a private repository, you'll need to create a different access token with a scope that includes read-only access to that repo.

### Maximum number of issues to return (`max_issues`)
Because of API rate limits, fetching all activity data from a repo can take a long time. This parameter controls the number of issues for which data will be collected. Setting it to a positive integer `n` will return data from the `n` most recent issues with status "closed" (or in any state, with `only_closed=False`). Setting it to `None` will return the activity data for all of them.

### Open and closed issues (`only_closed`)
By default only closed issues and pull requests are extracted, so every trace is complete. With `only_closed=False`, open ones are included as well. Their traces are still running at extraction time (right-censored), which matters for duration and outcome analyses. GitHub's listing leaves out a few issues that can still be requested one by one, so every number that the listing skips is requested once (deleted issues, discussions and issues moved to another repository are passed over). With `only_closed=True` these numbers include every open issue, which is passed over after its request. The listing is read page by page while the extraction runs, so an issue opened in the meantime makes another one appear twice, and that one is extracted once.

### Issues and pull requests
GitHub's REST API gives a pull request as an issue with a `pull_request` field, and issues and pull requests share one sequence of numbers. They have their own lifecycles (reviews, commits and merges only happen on pull requests), so they become objects of two types, `issue` and `pull_request`, with the same attributes (`number`, `title`, `timeline_url`). Object-centric tools then see the two lifecycles apart, and a pull request that refers to an issue is a relation between the two types.

### Event attributes
GitHub's timeline events carry more information than the event type. Besides `author_association`, the following values are stored as event attributes when an event has them:

| Attribute      | Event types                   | Value |
|----------------|-------------------------------|-------|
| `label`        | `labeled`, `unlabeled`        | Label name |
| `review_state` | `reviewed`                    | `approved`, `changes_requested` or `commented`: the state the review was submitted with, also when it was dismissed later (the dismissal is its own `review_dismissed` event) |
| `review_id`    | `reviewed`, `review_dismissed` | GitHub's id of the review, which links a dismissal to the review it dismissed |
| `commit_id`    | `closed`, `referenced`, `merged`, `reviewed`, `head_ref_force_pushed` | SHA of the commit involved, for example the commit that closed an issue |
| `state_reason` | `closed`, `reopened`          | For example `completed`, `not_planned` or `duplicate`. GitHub leaves it empty for many closures |
| `milestone`    | `milestoned`, `demilestoned`  | Milestone title |
| `title_from`, `title_to` | `renamed`           | The title before and after the rename |
| `inferred_from` | `closed`                     | `closed_at` on a closing that GitHub has no event for (see below) |

These attributes are read from timeline events only. The `created` event is built from the issue itself, whose milestone and state reason describe the issue at extraction time, not at creation. An issue's `title` gets its dated history: the title at opening (the first rename's `title_from`), then the title after every rename.

GitHub's timeline groups the comments on a line of a pull request's diff (`line-commented`) and on a commit (`commit-commented`) into one record without a time of its own. Each of these comments becomes an event of that type, with the comment's time and author.

GitHub has no `closed` event for a few closed items. When an item is closed and its last `closed` or `reopened` event is not a closing, a `closed` event is added at the item's closing time (`closed_at`), without an actor, with the item's state reason and the attribute `inferred_from` set to `closed_at`.

### Long timelines
GitHub lists at most 310 issue events per issue or pull request: its REST timeline, its REST event list and GraphQL's timeline all stop at the 310th. Comments, reviews, commits and cross-references are not issue events, so only the other events (labels, mentions, subscriptions, closings, merges and so on) are cut. An item with at least 200 listed issue events is therefore completed from GraphQL's timeline filtered by event type, which also returns the later events (again at most 310 of each type). The events whose node id the REST timeline lacks are added at their place in time. `mentioned`, `subscribed` and `unsubscribed` events are taken from GraphQL, provided that GraphQL gives the same actor as REST for every such event that REST lists for the item. Every other event is requested from REST by its id (`GET /repos/{owner}/{repo}/issues/events/{id}`), which gives it in the timeline's form, with the name a label had at the time (GraphQL gives a renamed label's current name).

Project (V2) events and `converted_from_draft` events need the token scope `read:project`. Without it, the ones past the limit stay missing. The returned summary (`completed_timelines`) lists the completed items, the events added per type, the types that GraphQL lists 310 times for an item (which may lack later events even there), the REST events that GraphQL does not list, and the types that the token could not read. This costs about one GraphQL point per 100 events of an item's most frequent type, and one REST request per added event other than a mention or subscription.

The timeline lists at most 250 commits of a pull request, as do the pull request's commit list and GraphQL. A pull request with 250 listed commits gets the others from the comparison of its base and head (`GET /repos/{owner}/{repo}/compare/{base}...{head}`, read page by page), in the timeline's form, after the listed commits. The summary gives their number per pull request (`commits_added`). This costs one request for the pull request and one per 100 commits.

### Commit objects
The same commit can appear in several pull requests, for example when work moves to a new pull request. Such a commit is one object that is linked to every pull request in which it appears. A `referenced` event (a commit mentioned the issue) is linked (qualifier `commit`) to the commit that made the reference when that commit is one of the extracted commits.

### Cross-references
A `cross-referenced` event means that another issue or pull request mentions this one, in the same repository or in another. The event is linked (qualifier `source`) to the item that made the reference, and the referenced issue gets an object-to-object relation `referenced_by` to it, at the time of the reference. If that item is part of the extraction, the link goes to its `issue` or `pull_request` object. Otherwise (another repository, or this repository but not extracted) it becomes a lightweight `external_issue` object with the fields that come with the reference: repository, number, kind (issue or pull request), URL, title, state, opening, closing and merge times, and its author (object-to-object relation `created`). The title, state, closing and merge times are values at extraction. No other repository is extracted.

### Branch updates (`push_records`)
Git dates of commits do not say when a commit reached GitHub, and rebases rewrite them. With `push_records=True`, the updates of each pull request's branch come from GitHub's repository activity list (`GET /repos/{owner}/{repo}/activity`), with GitHub's time: a `pushed` event per update (`push_type`, `branch`, `before_sha`, `after_sha`), linked to the pull request, the account that pushed and (qualifier `head`) the commit at the branch head when that commit is extracted. A force-push that the timeline already has as `head_ref_force_pushed` only gains the heads before and after. A pull request gets its branch's updates from the branch's creation (or the closing of an earlier pull request from the same branch, or its own opening). Updates made while it was closed are left out. GitHub keeps the activity list only from some date on and only for branches of the repository itself (not forks), so pull requests outside that coverage get no `pushed` events. This costs one request per 100 pull requests and one per 100 records of the list.

### Speed and robustness
- Issues are read from the issue listing, without one extra request per issue, and lists are requested 100 items per page. One lazy GitHub client is reused for all requests, and PyGithub's 0.25 s pause before every request is switched off (GitHub asks for pauses only between write requests).
- Timelines are fetched 100 items ahead, and the creation dates of the accounts they mention are looked up together: one GraphQL request per 100 accounts instead of one request per account. Accounts that GraphQL does not confirm are looked up one by one as before.
- Together this needs fewer than half the requests of PyStack't 0.1.0 and less than half the time, with the same traces: on the 60 newest closed issues of camunda/camunda-modeler, 62 instead of 150 requests.
- Accounts that were deleted or suspended still appear on timelines, but their profile can no longer be fetched. Their objects get the attributes that the timeline provides, and the issue is extracted normally.
- Failed requests are repeated. PyGithub's `GithubRetry` repeats a server error or a lost connection after waits of 0, 10, 20, 40 and 80 s and then 120 s each, about an hour in all, and waits out a rate limit also when GitHub answers it with 429 instead of 403, a response that breaks off while it is read is repeated after 5, 10, 20 and 40 s, and GraphQL's rate limit, which GitHub reports with status 200, is waited out as GitHub's documentation asks.
- If an issue cannot be extracted (for example after a GitHub error that the repeats do not overcome), it is skipped as a whole: nothing that was already mapped for that issue is kept, and the returned summary lists it. The extraction goes on with the next issue.

### Intermediate save functionality (`save_after_num_issues`)
To mitigate the risk of forced system restarts and GitHub API outages, intermediate save functionality was added. Setting it to a reasonable number such as 500 or 1000 does not impact total extraction times and greatly decreases potential disappointment. The default value is 5000.

### Output database file (`quack_db`) and schema (`schema`)
The extracted data will be stored in a DuckDB database using the Stack't relational schema. The tables will be stored in the given `schema`; the default schema is main. If the file does not exist yet, a new file will be created. Existing tables in `schema` will be overwritten.

To explore the data, you'll need a database manager. You can follow this [DuckDB guide](https://duckdb.org/docs/guides/sql_editors/dbeaver.html) to download and install **DBeaver** for easy access.  

## 📜 Data Usage Policies
Please ensure that you extract and use the data in **compliance with GitHub policies**, including [Information Usage Restrictions](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies#7-information-usage-restrictions) and [API Terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#h-api-terms).
