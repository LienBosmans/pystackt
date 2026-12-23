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

The function returns a summary of what was added and what was left out (see [Returned summary](#returned-summary)). What a failed request left out is also printed as a warning at the end. The objects, events, attributes and relations of the log are listed in the [overview of the output](github_OCED.md).


### Generating a GitHub Access Token (`GITHUB_ACCESS_TOKEN`)
To generate a GitHub access token, go to [GitHub Developer Settings](https://github.com/settings/tokens), click **"Generate new token (classic)"**, and proceed without selecting any scopes (leave all checkboxes unchecked), apart from `read:project`, which GraphQL needs for the projects of board events and for the project events of long timelines. Copy the token and store it securely, as it won’t be shown again.

Without `read:project`, GraphQL refuses the project of board events, or board events as a whole. What it refuses is left out for the rest of the extraction, and every other detail is still added.

### GithHub Repository (`repo_owner`/`repo_name`)
These values are used to identify the GitHub repository from which the activity data will be extracted. You don't need to own or fork the repository. Permission to view the repository is sufficient, which is always the case for public repositories. If you want to extract data from a private repository, you'll need to create a different access token with a scope that includes read-only access to that repo. A fine-grained token needs read access to its issues, pull requests and contents (the releases and their comparisons). Without access to the pull requests, they get no branches and none of the reviews that only the review list has, and without access to the contents, merges get no release events. The repository is identified by its full name as GitHub gives it, so the name given may differ in case, or be the former name of a renamed repository.

### Maximum number of issues to return (`max_issues`)
Because of API rate limits, fetching all activity data from a repo can take a long time. This parameter controls the number of issues for which data will be collected. Setting it to a positive integer `n` will return data from the `n` most recent issues with status "closed" (or in any state, with `only_closed=False`). Setting it to `None` will return the activity data for all of them.

### Open and closed issues (`only_closed`)
By default only closed issues and pull requests are extracted, so every trace is complete. With `only_closed=False`, open ones are included as well. Their traces are still running at extraction time (right-censored), which matters for duration and outcome analyses. GitHub's listing leaves out a few issues that can still be requested one by one, so every number that the listing skips is requested once, and deleted issues, discussions and issues moved to another repository are passed over. With `only_closed=True`, the open issues among these numbers are read from the listing of open issues (one request per 100) instead of one by one.

### Issues and pull requests
GitHub's REST API gives a pull request as an issue with a `pull_request` field, and the two share one sequence of numbers. They have their own lifecycles (reviews, commits and merges only happen on pull requests), so they become objects of two types, `issue` and `pull_request`, and a pull request that refers to an issue is a relation between the two types.

### Events
Each event of GitHub's timeline becomes an event of the same type, with the attributes listed in the [overview of the output](github_OCED.md). Beyond the timeline as GitHub gives it:

- An issue's `title` gets its dated history: the title at opening (the first rename's `title_from`), then the title after every rename.
- GitHub's timeline groups the comments on a line of a pull request's diff (`line-commented`) and on a commit (`commit-commented`) into one record without a time of its own. Each of these comments becomes an event of that type, with the comment's time and author.
- GitHub has no `closed` event for a few closed items. When an item is closed and its last `closed` or `reopened` event is not a closing, a `closed` event is added at the item's closing time (`closed_at`), without an actor, with the item's state reason and `inferred_from` set to `closed_at`.

### Long timelines
GitHub lists at most 310 issue events per issue or pull request, in its REST timeline, its REST event list and GraphQL's timeline. Comments, reviews, commits and cross-references are not issue events, so only the other events (labels, mentions, subscriptions, closings, merges and so on) are cut. An item with at least 200 listed issue events is therefore completed from GraphQL's timeline filtered by event type, which gives up to 310 events of each type. The events that the REST timeline lacks are added at their place in time: mentions and subscriptions from GraphQL when GraphQL gives the same actors as REST, every other event from REST by its id (`GET /repos/{owner}/{repo}/issues/events/{id}`), which gives the name a label had at the time. Without `read:project`, the project (V2) and `converted_from_draft` events past the limit stay missing. If completing a timeline fails, the item keeps its REST timeline. This costs about one GraphQL point per 100 events of an item's most frequent type, and one REST request per added event other than a mention or subscription.

The timeline lists at most 250 commits of a pull request, as do the pull request's commit list and GraphQL. A pull request with 250 listed commits gets the others from the comparison of its base and head (`GET /repos/{owner}/{repo}/compare/{base}...{head}`), after the listed commits. This costs one request for the pull request and one per 100 commits.

### Reviews
GitHub's timeline leaves out reviews that consist only of replies in review threads. Every pull request's reviews are therefore also read from its review list (`GET /repos/{owner}/{repo}/pulls/{n}/reviews`), and those that the timeline lacks are added at their time as `reviewed` events. Pending reviews, which only their author sees, are passed over. If the review list cannot be read, the pull request keeps the reviews of its timeline. This costs one request per pull request and one per further 100 reviews.

### What GraphQL adds
The REST form of some events lacks what they refer to. Before a batch of items is mapped, GraphQL's timeline of each item that has such events is read, filtered by these types, and its events are matched to the REST events by node id. Project (V2) events get their project, whether the project's automation made them, and the statuses before and after a status change. Links between items (connected, sub-issue, parent, blocking and duplicate events) get the other item, an extracted item or an `external_issue` object as for cross-references. The closing of an issue gets the pull request whose merge closed it, and the original of a duplicate. Issue type events get the issue type, and a change of a pull request's target branch the branches before and after.

An event whose project, issue type or other item GraphQL no longer gives (deleted, or no longer visible) stays without it. If the additions of GraphQL (these details, the commands and the diff) fail for a batch of items, they are made item by item, and an item for which they still fail with a GitHub, network or GraphQL error is mapped without any of them. When GitHub cannot be reached, one small query tells whether GraphQL answers at all, and if it does not, the rest of the batch is mapped without the additions. Another error, such as a fault in the code, skips the item. Project, issue type and file objects are timed at their first use. This costs about one GraphQL point per 100 such events, with up to 10 items per query.

### Commands
Bots such as Kubernetes' Prow act on commands written in descriptions, comments and reviews: lines that start with /word, such as `/lgtm` or `/assign @someone`. These lines, outside HTML comments, are kept (each cut at 100 characters) in the attribute `commands`, one per line, and the text itself is not kept. They are taken from each text as first written, so that a command added by a later edit is not shown at the time of the text: a text that was edited is looked up in GitHub's edit history (GraphQL's `userContentEdits`), whose oldest entry is the text at its creation. A text whose first version the history no longer holds gets no commands. Every description, and every comment and review edited after it was posted, is looked up, 50 per GraphQL query.

### Branches and diff of a pull request
A pull request gets, from the pull request listing, its head and target branches and whether the head is in a fork (told by the owner in the head's label, which stays when the fork is deleted). The branch names are values at extraction: GitHub renames them in open pull requests when a branch is renamed. From GraphQL it gets its diff at extraction, with a `file` object for each changed file, of which GitHub lists at most 3,000. The listing is read newest first and only as far as the extracted items need (all of it with `push_records`). If it fails, the pull requests that it has not given get no branches. This costs one request per 100 pull requests and about one GraphQL point per 300 changed files.

### Releases
A merged pull request gets a `released` event at the publication of the first full release that contains its merge commit, and a `prereleased` event at the publication of the first release that contains it when that is a prerelease. A release contains the commits of the comparison of its tag with an earlier tag (`GET /repos/{owner}/{repo}/compare/{earlier}...{tag}`): the release published just before it for a prerelease, the full release published before it for a full release. The first release lists no commits, and only the releases published at or after the earliest merge extracted are compared. A release published before the merge that lists its commit (its tag moved later) is passed over. Two pull requests can have the same merge commit, when the commits of one were already in the base through the other, and each gets its events. GitHub lists at most the newest 10,000 commits of a comparison, so a merge among the older ones gets no event from that release. If the release listing fails, merges get no release events. This costs one request per 100 releases and one per 100 commits of each comparison.

### Commit objects
The same commit can appear in several pull requests, for example when work moves to a new pull request. Such a commit is one object that is linked to every pull request in which it appears. A `referenced` event (a commit mentioned the issue) is linked (qualifier `commit`) to the commit that made the reference when that commit is one of the extracted commits.

### Cross-references
A `cross-referenced` event means that another issue or pull request mentions this one, in the same repository or in another. The event is linked (qualifier `source`) to the item that made the reference, and the referenced issue gets an object-to-object relation `referenced_by` to it, at the time of the reference. If that item is part of the extraction, the link goes to its `issue` or `pull_request` object. Otherwise (another repository, or this repository but not extracted) it becomes a lightweight `external_issue` object with the fields that come with the reference. No other repository is extracted.

### Branch updates (`push_records`)
Git dates of commits do not say when a commit reached GitHub, and rebases rewrite them. With `push_records=True`, the updates of each pull request's branch come from GitHub's repository activity list (`GET /repos/{owner}/{repo}/activity`), with GitHub's time: a `pushed` event per update, linked to the pull request, the account that pushed and (qualifier `head`) the commit at the branch head when that commit is extracted. A force-push that the timeline already has as `head_ref_force_pushed` only gains the heads before and after. A pull request gets its branch's updates from the branch's creation (or the closing of an earlier pull request from the same branch, or its own opening), and not those made while it was closed. GitHub keeps the activity list only from some date on and only for branches of the repository itself (not forks), so pull requests outside that coverage get no `pushed` events. This costs one request per 100 pull requests and one per 100 records of the list.

### Speed and robustness
- Issues are read from the issue listing without one extra request per issue, lists are requested 100 items per page, and the creation dates of accounts are looked up 100 per GraphQL request.
- On the 60 newest closed issues of camunda/camunda-modeler, PyStack't 0.1.0 needed 150 requests and 123 s. This version needed 65 requests for the same items, timelines and profiles and 70 for the additions (55 of them review lists), in about 110 s, and kept every event of 0.1.0 at the same time, on the same item and with the same actor.
- Accounts that were deleted or suspended still appear on timelines, but their profile can no longer be fetched. Their objects get the attributes that the timeline provides.
- Failed requests are repeated: a server error or a lost connection for about an hour (PyGithub's `GithubRetry`), and a response that breaks off after 5, 10, 20 and 40 s. A rate limit of REST or GraphQL is waited out.
- If an issue cannot be extracted after the repeats, it is skipped as a whole, and the extraction goes on with the next issue. An addition that fails only leaves the item without it.
- After the last item, the links to items mapped later and to items outside the extraction are made. A link whose lookup fails is left out, and the log is stored even if a later step fails, before the error is raised.

### Returned summary
| Key | Content |
|-----|---------|
| `skipped` | Items skipped because of an error (number: message). |
| `push_records` | With `push_records=True`: the activity records and the time of the first, the pull requests and those with updates, the `pushed` events, and the force-pushes matched to `head_ref_force_pushed` events. |
| `links_unresolved` | Links not made after the last item (event id and qualifier: error). |
| `releases` | The `released` and `prereleased` events, the merges that a release published before them lists (`published_before_the_merge`), and the published releases. |
| `completed_timelines` | Long timelines: the items checked and completed, the events added per type, the types that GraphQL lists 310 times for an item (`types_at_listing_limit`, which may lack later events even there), the REST events that GraphQL does not list (`listed_by_rest_only`), the events that REST did not return by id (`events_unavailable`), the types refused without `read:project` (`types_unavailable`), the commits added per pull request and the pull requests whose own commit count differs from the listed and added commits (`commits_unmatched`), and the items whose completion failed (`items_not_completed`). |
| `enrichment` | The reviews added per pull request, the events with and without details per type, the texts whose first version differs from the current one and those whose first version is unavailable, the pull requests with more changed files than GitHub listed (`files_capped`), the compared releases without commits, which are the first release and those whose comparison GitHub refused (`releases_without_commits`), the releases whose comparison GitHub cut (`releases_capped`), the items mapped without the additions of GraphQL (`items_without_additions`), the pull requests whose review list failed (`review_lists_unavailable`), what GraphQL refused for lack of a scope (`refused_for_scope`), and the error of a failed pull request or release listing (`branches_unavailable`, `releases_unavailable`). |

The completed timelines and the additions are counted when they are fetched, so the counts include an item that was skipped afterwards, and the additions of an attempt that failed are not counted.

### Intermediate save functionality (`save_after_num_issues`)
To mitigate the risk of forced system restarts and GitHub API outages, intermediate save functionality was added. Setting it to a reasonable number such as 500 or 1000 does not impact total extraction times and greatly decreases potential disappointment. The default value is 5000. An intermediate save holds the items mapped so far, without what is added after the last item: the links to items mapped later or outside the extraction, the `released` and `prereleased` events, the commit links of `referenced` and `pushed` events, and the times of first use of project, issue type and file objects. The final save has all of it.

### Output database file (`quack_db`) and schema (`schema`)
The extracted data will be stored in a DuckDB database using the Stack't relational schema. The tables will be stored in the given `schema`; the default schema is main. If the file does not exist yet, a new file will be created. Existing tables in `schema` will be overwritten.

To explore the data, you'll need a database manager. You can follow this [DuckDB guide](https://duckdb.org/docs/guides/sql_editors/dbeaver.html) to download and install **DBeaver** for easy access.  

## 📜 Data Usage Policies
Please ensure that you extract and use the data in **compliance with GitHub policies**, including [Information Usage Restrictions](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies#7-information-usage-restrictions) and [API Terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#h-api-terms).
