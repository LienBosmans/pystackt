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

The function returns a summary: the issues skipped because of an error (number: message), with `push_records` the counts of the activity records and `pushed` events, the completed timelines (see Long timelines), the releases (see Releases), the counts of what the review list and GraphQL added (`enrichment`, see What GraphQL adds), and the links that could not be made after the last item (`links_unresolved`, see Speed and robustness). The completed timelines and the additions are counted when they are fetched, so the counts include an item that was skipped afterwards, and the additions of an attempt that failed are not counted. What a failed request left out is also printed as a warning at the end.


### Generating a GitHub Access Token (`GITHUB_ACCESS_TOKEN`)
To generate a GitHub access token, go to [GitHub Developer Settings](https://github.com/settings/tokens), click **"Generate new token (classic)"**, and proceed without selecting any scopes (leave all checkboxes unchecked), apart from `read:project`, which GraphQL needs for the projects and statuses of board events (see [What GraphQL adds](#what-graphql-adds)) and for the project events of long timelines (see [Long timelines](#long-timelines)). Copy the token and store it securely, as it won’t be shown again.

Without `read:project`, GraphQL refuses the project of board events, or board events as a whole. What it refuses is left out for the rest of the extraction, every other detail is still added, and the summary names what was refused (`enrichment.refused_for_scope`).

### GithHub Repository (`repo_owner`/`repo_name`)
These values are used to identify the GitHub repository from which the activity data will be extracted. You don't need to own or fork the repository. Permission to view the repository is sufficient, which is always the case for public repositories. If you want to extract data from a private repository, you'll need to create a different access token with a scope that includes read-only access to that repo. A fine-grained token needs read access to its issues, pull requests and contents (the releases and their comparisons). Without access to the pull requests, they get no branches (`enrichment.branches_unavailable`) and none of the reviews that only the review list has (`enrichment.review_lists_unavailable`), and without access to the contents, merges get no release events (`enrichment.releases_unavailable`). The repository is identified by its full name as GitHub gives it, so the name given may differ in case, or be the former name of a renamed repository.

### Maximum number of issues to return (`max_issues`)
Because of API rate limits, fetching all activity data from a repo can take a long time. This parameter controls the number of issues for which data will be collected. Setting it to a positive integer `n` will return data from the `n` most recent issues with status "closed" (or in any state, with `only_closed=False`). Setting it to `None` will return the activity data for all of them.

### Open and closed issues (`only_closed`)
By default only closed issues and pull requests are extracted, so every trace is complete. With `only_closed=False`, open ones are included as well. Their traces are still running at extraction time (right-censored), which matters for duration and outcome analyses. GitHub's listing leaves out a few issues that can still be requested one by one, so every number that the listing skips is requested once (deleted issues, discussions and issues moved to another repository are passed over). With `only_closed=True`, the numbers of the open issues are read from the listing of open issues instead (one request per 100), down to the oldest number extracted, and only an open issue that this listing misses is requested and then passed over. The listing is read page by page while the extraction runs, so an issue opened in the meantime makes another one appear twice, and that one is extracted once.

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
| `commands`     | `created`, `commented`, `reviewed` | The command lines of the description, comment or review as first written, one per line (see Commands) |
| `via_app`      | any                           | The GitHub App through which the event was made, such as `copilot-pull-request-reviewer` or `copilot-swe-agent` |
| `status_from`, `status_to` | `project_v2_item_status_changed` | The status on the board before and after (see What GraphQL adds) |
| `automated`    | project (V2) events           | `true` if the project's own automation made the change |
| `base_from`, `base_to` | `base_ref_changed`, `automatic_base_change_succeeded` | The target branch before and after |

These attributes are read from timeline events only. The `created` event is built from the issue itself, whose milestone and state reason describe the issue at extraction time, not at creation, so it gets only `commands` (from the description as first written) and `via_app`. An issue's `title` gets its dated history: the title at opening (the first rename's `title_from`), then the title after every rename.

GitHub's timeline groups the comments on a line of a pull request's diff (`line-commented`) and on a commit (`commit-commented`) into one record without a time of its own. Each of these comments becomes an event of that type, with the comment's time and author.

GitHub has no `closed` event for a few closed items. When an item is closed and its last `closed` or `reopened` event is not a closing, a `closed` event is added at the item's closing time (`closed_at`), without an actor, with the item's state reason and the attribute `inferred_from` set to `closed_at`.

### Long timelines
GitHub lists at most 310 issue events per issue or pull request: its REST timeline, its REST event list and GraphQL's timeline all stop at the 310th. Comments, reviews, commits and cross-references are not issue events, so only the other events (labels, mentions, subscriptions, closings, merges and so on) are cut. An item with at least 200 listed issue events is therefore completed from GraphQL's timeline filtered by event type, which also returns the later events (again at most 310 of each type). GraphQL can end such a filtered timeline early, with fewer events than asked for and no next page (seen on board status changes), and gives the rest after the last cursor. So a filtered timeline is read on after its last cursor while GraphQL counts more events (`totalCount`) than it has given and its pages bring events, here and for the details below. The events whose node id the REST timeline lacks are added at their place in time. `mentioned`, `subscribed` and `unsubscribed` events are taken from GraphQL, provided that GraphQL gives the same actor as REST for every such event that REST lists for the item. Every other event is requested from REST by its id (`GET /repos/{owner}/{repo}/issues/events/{id}`), which gives it in the timeline's form, with the name a label had at the time (GraphQL gives a renamed label's current name).

Project (V2) events and `converted_from_draft` events need the token scope `read:project`. Without it, the ones past the limit stay missing. The returned summary (`completed_timelines`) lists the completed items, the events added per type, the types that GraphQL lists 310 times for an item (which may lack later events even there), the REST events that GraphQL does not list, and the types that the token could not read. If completing a timeline fails (a GitHub, network or GraphQL error after the repeats), the item keeps its REST timeline and is listed (`completed_timelines.items_not_completed`). This costs about one GraphQL point per 100 events of an item's most frequent type, and one REST request per added event other than a mention or subscription.

The timeline lists at most 250 commits of a pull request, as do the pull request's commit list and GraphQL. A pull request with 250 listed commits gets the others from the comparison of its base and head (`GET /repos/{owner}/{repo}/compare/{base}...{head}`, read page by page), in the timeline's form, after the listed commits. The summary gives their number per pull request (`commits_added`). If the comparison fails, the pull request keeps its listed commits and is listed as for a timeline (`items_not_completed`). This costs one request for the pull request and one per 100 commits.

### Reviews
GitHub's timeline leaves out reviews that consist only of replies in review threads. Every pull request's reviews are therefore also read from its review list (`GET /repos/{owner}/{repo}/pulls/{n}/reviews`), and those that the timeline lacks are added at their time as `reviewed` events, with the state in lower case as in the timeline. Pending reviews, which only their author sees, are passed over. The summary gives their number per pull request (`enrichment.reviews_added`). If the review list cannot be read, the pull request keeps the reviews of its timeline and is listed (`enrichment.review_lists_unavailable`). This costs one request per pull request and one per further 100 reviews.

### What GraphQL adds
The REST form of some events lacks what they refer to. Before a batch of items is mapped, GraphQL's timeline of each item that has such events is read, filtered by these types, and its events are matched to the REST events by node id:

- Project (V2) events (`added_to_project_v2`, `removed_from_project_v2`, `project_v2_item_status_changed`, `converted_from_draft`) are linked (qualifier `project`) to a `project` object, key its address, with its `number` and `title` at extraction, and get `automated` and, for a status change, `status_from` and `status_to`.
- Links between items (`connected` and `disconnected`, sub-issue, parent-issue, blocking and blocked-by events, and duplicate marks) are linked to the other item (qualifiers `linked`, `sub_issue`, `parent`, `blocked_by`, `blocking`, `canonical` for the original of a duplicate, `duplicate` for a duplicate of the original), an extracted item or an `external_issue` object as for cross-references.
- The closing of an issue is linked to the pull request whose merge closed it (`closer`), and to the original when the issue was closed as a duplicate (`duplicate_of`).
- Issue type events are linked to an `issue_type` object, key its name at extraction (`issue_type`, and `previous_issue_type` for a change).
- A change of a pull request's target branch gets `base_from` and `base_to`.

An event whose project, issue type or other item GraphQL no longer gives (deleted, or no longer visible, such as an item of a private repository) stays without it, and the summary counts the events that GraphQL did not list (`enrichment.events_without_details`). If the additions (these details, the commands and the diff) fail for a batch of items, they are made item by item, and an item for which they still fail with a GitHub, network or GraphQL error is mapped without any of them and listed in the summary (`enrichment.items_without_additions`). When an item fails because GitHub could not be reached after the repeats (see Speed and robustness), one small query tells whether GraphQL answers at all, and if it does not, the remaining items of the batch are mapped without the additions too, so that an outage costs the repeats of three queries per batch instead of one per item. Another error, such as a fault in the code, skips the item. A project, issue type or file object is timed at its first use, since items are mapped newest first. This costs about one GraphQL point per 100 such events, with up to 10 items per query.

### Commands
Bots such as Kubernetes' Prow act on commands written in descriptions, comments and reviews: lines that start with /word, such as `/lgtm` or `/assign @someone`. These lines, outside HTML comments, are kept as written (each cut at 100 characters) in the attribute `commands`, one per line. They are taken from each text as first written, so that a command added by a later edit is not shown at the time of the text: a text that was edited is looked up in GitHub's edit history (GraphQL's `userContentEdits`), whose oldest entry is the text at its creation. A text whose first version the history no longer holds gets no commands, and the summary counts them (`enrichment.first_versions_unavailable`). The text itself is not kept. Every description, and every comment and review edited after it was posted (its `updated_at` differs from its time), is looked up, 50 per GraphQL query.

### Branches and diff of a pull request
A pull request object gets, from the pull request listing, the branch it was opened from (`head_branch`), whether that branch is in a fork (`from_fork`, from the owner in the head's label, which stays when the fork is deleted) and its target branch (`base_branch`, at opening and after each change of the target). The branch names are values at extraction: GitHub renames them in the open pull requests when a branch is renamed. From GraphQL it gets its diff at extraction: `additions`, `deletions`, `changed_files`, and a `file` object for each changed file, key its path, linked from the pull request (object-to-object relation `changed`). GitHub lists at most 3,000 files of a pull request. The listing is read newest first and only as far as the extracted items need (all of it with `push_records`). If it fails, the pull requests that it has not given get no branches, and the summary gives the error (`enrichment.branches_unavailable`). This costs one request per 100 pull requests for the listing and about one GraphQL point per 300 changed files.

### Releases
The repository's published releases are read with whether each is a prerelease (such as an alpha or a release candidate) and the commits that it adds to an earlier release (the comparison of the two tags, `GET /repos/{owner}/{repo}/compare/{earlier}...{tag}`, page by page): the comparison of a prerelease starts from the release published just before it, and that of a full release from the full release published before it, or from the first release when there is none. The earliest release whose comparison lists a commit is then the first release that contains it, and the earliest full release that lists it the first full release that contains it. A merged pull request gets a `released` event at the publication of the first full release that contains its merge commit, and a `prereleased` event at the publication of the first release that contains it when that is a prerelease, each linked to a `release` object (key its tag, with `tag`, `url` and `prerelease`, qualifier `release`). Two pull requests can have the same merge commit, when the commits of one were already in the base through the other, and each gets its events. Only the releases published at or after the merge count: a release published before it that lists its commit (its tag moved later) is passed over, and the summary counts such merges (`releases.published_before_the_merge`). The first release lists no commits. Only the releases published at or after the earliest merge extracted are compared, so that an extraction of recent items compares only recent releases. If the release listing fails (for example a token without access to the repository's contents), merges get no release events, and the summary gives the error (`enrichment.releases_unavailable`). GitHub lists at most 10,000 commits of a comparison, the newest. A release whose comparison has more keeps those and is listed with both numbers (`enrichment.releases_capped`), and a merge among the older commits gets no event from it, or one from a later release whose comparison lists it. This costs one request per 100 releases and one per 100 commits of each comparison.

### Commit objects
The same commit can appear in several pull requests, for example when work moves to a new pull request. Such a commit is one object that is linked to every pull request in which it appears. A `referenced` event (a commit mentioned the issue) is linked (qualifier `commit`) to the commit that made the reference when that commit is one of the extracted commits.

### Cross-references
A `cross-referenced` event means that another issue or pull request mentions this one, in the same repository or in another. The event is linked (qualifier `source`) to the item that made the reference, and the referenced issue gets an object-to-object relation `referenced_by` to it, at the time of the reference. If that item is part of the extraction, the link goes to its `issue` or `pull_request` object. Otherwise (another repository, or this repository but not extracted) it becomes a lightweight `external_issue` object with the fields that come with the reference: repository, number, kind (issue or pull request), URL, title, state, opening, closing and merge times, and its author (object-to-object relation `created`). The title, state, closing and merge times are values at extraction. No other repository is extracted.

### Branch updates (`push_records`)
Git dates of commits do not say when a commit reached GitHub, and rebases rewrite them. With `push_records=True`, the updates of each pull request's branch come from GitHub's repository activity list (`GET /repos/{owner}/{repo}/activity`), with GitHub's time: a `pushed` event per update (`push_type`, `branch`, `before_sha`, `after_sha`), linked to the pull request, the account that pushed and (qualifier `head`) the commit at the branch head when that commit is extracted. A force-push that the timeline already has as `head_ref_force_pushed` only gains the heads before and after. A pull request gets its branch's updates from the branch's creation (or the closing of an earlier pull request from the same branch, or its own opening). Updates made while it was closed are left out. GitHub keeps the activity list only from some date on and only for branches of the repository itself (not forks), so pull requests outside that coverage get no `pushed` events. This costs one request per 100 pull requests and one per 100 records of the list.

### Speed and robustness
- Issues are read from the issue listing, without one extra request per issue, and lists are requested 100 items per page. One lazy GitHub client is reused for all requests, and PyGithub's 0.25 s pause before every request is switched off (GitHub asks for pauses only between write requests).
- Timelines are fetched 100 items ahead, and the creation dates of the accounts they mention are looked up together: one GraphQL request per 100 accounts instead of one request per account. Accounts that GraphQL does not confirm are looked up one by one as before.
- What PyStack't 0.1.0 extracts thus takes less than half of its requests, and the additions described above (review lists, releases, branches and what GraphQL adds) take about as many again. On the 60 newest closed issues of camunda/camunda-modeler, PyStack't 0.1.0 needed 150 requests and 123 s. This version needed 65 requests for the repository and the same items, timelines and profiles and 70 for the additions (55 of them review lists), in about 110 s, and kept every event of 0.1.0 at the same time, on the same item and with the same actor.
- Accounts that were deleted or suspended still appear on timelines, but their profile can no longer be fetched. Their objects get the attributes that the timeline provides, and the issue is extracted normally.
- Failed requests are repeated. PyGithub's `GithubRetry` repeats a server error or a lost connection after waits of 0, 10, 20, 40 and 80 s and then 120 s each, about an hour in all, and waits out a rate limit also when GitHub answers it with 429 instead of 403, a response that breaks off while it is read is repeated after 5, 10, 20 and 40 s, and GraphQL's rate limit, which GitHub reports with status 200, is waited out as GitHub's documentation asks.
- If an issue cannot be extracted (for example after a GitHub error that the repeats do not overcome), it is skipped as a whole: nothing that was already mapped for that issue is kept, and the returned summary lists it. The extraction goes on with the next issue. An addition that fails (the completion of a long timeline, the review list, what GraphQL adds) only leaves the item without it, as described above.
- After the last item, the links to items mapped later and to items outside the extraction are made, which can look up their authors. A link whose lookup fails is left out and listed (`links_unresolved`, event id and qualifier: error), and the log is stored even if a later step fails, before the error is raised.

### Intermediate save functionality (`save_after_num_issues`)
To mitigate the risk of forced system restarts and GitHub API outages, intermediate save functionality was added. Setting it to a reasonable number such as 500 or 1000 does not impact total extraction times and greatly decreases potential disappointment. The default value is 5000. An intermediate save holds the items mapped so far, without what is added after the last item: the links of cross-references and event details to items of the repository, the `released` and `prereleased` events, the commit links of `referenced` and `pushed` events, and the times of first use of project, issue type and file objects. The final save has all of it.

### Output database file (`quack_db`) and schema (`schema`)
The extracted data will be stored in a DuckDB database using the Stack't relational schema. The tables will be stored in the given `schema`; the default schema is main. If the file does not exist yet, a new file will be created. Existing tables in `schema` will be overwritten.

To explore the data, you'll need a database manager. You can follow this [DuckDB guide](https://duckdb.org/docs/guides/sql_editors/dbeaver.html) to download and install **DBeaver** for easy access.  

## 📜 Data Usage Policies
Please ensure that you extract and use the data in **compliance with GitHub policies**, including [Information Usage Restrictions](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies#7-information-usage-restrictions) and [API Terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#h-api-terms).
