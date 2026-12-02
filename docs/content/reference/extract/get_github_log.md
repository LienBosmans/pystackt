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
    extended_attributes=True,
    deduplicate_commits=True,
    link_cross_references=True,
    prefetch_workers=0
)
```

| Parameter              | Type     | Description   |
|------------------------|----------|---------------|
| `GITHUB_ACCESS_TOKEN`  | `str`    | Personal GitHub personal access token for API authentication. |
| `repo_owner`           | `str`    | Owner of the GitHub repository from which to extract issue activity data. |
| `repo_name`            | `str`    | Name of the repository from which to extract issue activity data. |
| `max_issues`           | `int`    | Limits the number of issues to extract. If `None`, data for all closed issues will be collected. |
| `save_after_num_issues`| `int`    | Enables intermediate saving after processing this many issues. Prevents data loss from interruptions. Defaults to 5000. |
| `quack_db`             | `str`    | Path to the DuckDB file where data will be stored using the Stack’t relational schema. A new file is created if it doesn't exist yet. |
| `schema`               | `str`    | Name of the schema in the DuckDB database file where data will be written. If schema already exists, it will be cleared first. |
| `only_closed`          | `bool`   | If `True` (default), only issues and pull requests that are closed are extracted. If `False`, open ones are included too. |
| `extended_attributes`  | `bool`   | If `True` (default), timeline events keep label names, review states, cross-reference sources, commit ids, state reasons and milestone titles as event attributes. |
| `deduplicate_commits`  | `bool`   | If `True` (default), a commit that appears in several pull requests is one commit object. |
| `link_cross_references`| `bool`   | If `True` (default), every `cross-referenced` event is linked to the issue or pull request that made the reference. |
| `prefetch_workers`     | `int`    | Number of threads that fetch timelines ahead of mapping. Default 0: one request at a time, as GitHub recommends. |


### Generating a GitHub Access Token (`GITHUB_ACCESS_TOKEN`)
To generate a GitHub access token, go to [GitHub Developer Settings](https://github.com/settings/tokens), click **"Generate new token (classic)"**, and proceed without selecting any scopes (leave all checkboxes unchecked). Copy the token and store it securely, as it won’t be shown again.

### GithHub Repository (`repo_owner`/`repo_name`)
These values are used to identify the GitHub repository from which the activity data will be extracted. You don't need to own or fork the repository. Permission to view the repository is sufficient, which is always the case for public repositories. If you want to extract data from a private repository, you'll need to create a different access token with a scope that includes read-only access to that repo.

### Maximum number of issues to return (`max_issues`)
Because of API rate limits, fetching all activity data from a repo can take a long time. This parameter controls the number of issues for which data will be collected. Setting it to a positive integer `n` will return data from the `n` most recent issues with status "closed" (or in any state, with `only_closed=False`). Setting it to `None` will return the activity data for all of them.

### Open and closed issues (`only_closed`)
By default only closed issues and pull requests are extracted, so every trace is complete. With `only_closed=False`, open ones are included as well. Their traces are still running at extraction time (right-censored), which matters for duration and outcome analyses.

### Richer event attributes (`extended_attributes`)
GitHub's timeline events carry more information than the event type. With `extended_attributes=True`, the following values are stored as event attributes when an event has them:

| Attribute      | Event types                   | Value |
|----------------|-------------------------------|-------|
| `label`        | `labeled`, `unlabeled`        | Label name |
| `review_state` | `reviewed`                    | `approved`, `changes_requested`, `commented` or `dismissed` |
| `source_issue` | `cross-referenced`            | URL of the issue or pull request that mentions this one (in any repository) |
| `commit_id`    | `closed`, `referenced`, `merged` | SHA of the commit involved, for example the commit that closed an issue |
| `state_reason` | `closed`, `reopened`          | For example `completed`, `not_planned`, `duplicate`; GitHub leaves it empty for many closures |
| `milestone`    | `milestoned`, `demilestoned`  | Milestone title |

These attributes are read from timeline events only. The `created` event is built from the issue itself, whose milestone and state reason describe the issue at extraction time, not at creation. Set `extended_attributes=False`, `deduplicate_commits=False` and `link_cross_references=False` to reproduce the output of PyStack't 0.1.0.

### Commit objects (`deduplicate_commits`)
The same commit can appear in several pull requests, for example when work moves to a new pull request. With `deduplicate_commits=True`, such a commit is one object that is linked to every pull request in which it appears.

### Cross-references (`link_cross_references`)
A `cross-referenced` event means that another issue or pull request mentions this one, in the same repository or in another. With `link_cross_references=True`, the event is linked (qualifier `source`) to the item that made the reference, and the referenced issue gets an object-to-object relation `referenced_by` to it, at the time of the reference. If that item is part of the extraction, the link goes to its `issue` object. Otherwise (another repository, or this repository but not extracted, for example still open) it becomes a lightweight `external_issue` object with the fields that come with the reference: repository, number, kind (issue or pull request), URL, title, state, opening, closing and merge times, and its author (object-to-object relation `created`). The state and closing time are as seen at extraction time. No other repository is extracted. Set `link_cross_references=False` (with `extended_attributes=False` and `deduplicate_commits=False`) to reproduce the output of PyStack't 0.1.0.

### Speed and robustness
- Issues are read from the issue listing, without one extra request per issue, and lists are requested 100 items per page. One lazy GitHub client is reused for all requests, and PyGithub's 0.25 s pause before every request is switched off (GitHub asks for pauses only between write requests).
- Timelines are fetched 100 items ahead, and the creation dates of the accounts they mention are looked up together: one GraphQL request per 100 accounts instead of one request per account. Accounts that GraphQL does not confirm are looked up one by one as before.
- Together this needs fewer than half the requests of PyStack't 0.1.0 and less than half the time, with the same output: on the 60 newest closed issues of camunda/camunda-modeler, 62 instead of 150 requests.
- `prefetch_workers=2` or `3` fetches timelines with that many threads; the output stays the same because items are still mapped one by one in listing order. Keep it at 0 for large extractions and shared tokens: GitHub recommends serial requests, and the hourly limit (5,000 requests for a personal token) is not raised.
- Accounts that were deleted or suspended still appear on timelines, but their profile can no longer be fetched. Their objects get the attributes that the timeline provides, and the issue is extracted normally.
- If an issue cannot be extracted (for example after a GitHub error), it is skipped as a whole: nothing that was already mapped for that issue is kept.

### Intermediate save functionality (`save_after_num_issues`)
To mitigate the risk of forced system restarts and GitHub API outages, intermediate save functionality was added. Setting it to a reasonable number such as 500 or 1000 does not impact total extraction times and greatly decreases potential disappointment. The default value is 5000.

### Output database file (`quack_db`) and schema (`schema`)
The extracted data will be stored in a DuckDB database using the Stack't relational schema. The tables will be stored in the given `schema`; the default schema is main. If the file does not exist yet, a new file will be created. Existing tables in `schema` will be overwritten.

To explore the data, you'll need a database manager. You can follow this [DuckDB guide](https://duckdb.org/docs/guides/sql_editors/dbeaver.html) to download and install **DBeaver** for easy access.  

## 📜 Data Usage Policies
Please ensure that you extract and use the data in **compliance with GitHub policies**, including [Information Usage Restrictions](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies#7-information-usage-restrictions) and [API Terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#h-api-terms).
