# 🗺️ Overview of `get_github_log` output

## Object Types  

| Object Type   | Description                               |
|---------------|-------------------------------------------|
| **Issue**     | An issue.                                 |
| **Pull request** | A pull request. GitHub's REST API gives it as an issue with a `pull_request` field. |
| **User**      | GitHub user accounts and commit authors.  |
| **Team**      | Represents GitHub teams.                  |
| **Commit**    | Represents individual commits, one object per commit (sha), also when a commit appears in several pull requests. |
| **External issue** | An issue or pull request outside the extraction (another repository, or not extracted) that references an extracted issue or pull request. |

> **Note:** The committer of a commit is a git identity, not a GitHub account: there is one user object per e-mail address, which is not stored, named after the committer (`committer:<name>`). One person can therefore have several such objects, and two of them can share a name. The attributes of an account (`login`, `type`, `url`) are its values at extraction, stamped with the account's creation time.  

## Object Attributes  

| Object  | Attribute           | Description                                           |
|---------|---------------------|-------------------------------------------------------|
| Issue, Pull request | **number** | Unique identifier for the issue or pull request.      |
| Issue, Pull request | **title** | Title of the issue or pull request: the title at opening, then the title after every rename. |
| Issue, Pull request | **timeline_url** | URL to the timeline of events related to the issue.   |
| User    | **id**              | Unique identifier for the user.                       |
| User    | **login**           | GitHub username of the user.                          |
| User    | **type**            | Type of user (e.g., "User" or "Bot").                 |
| User    | **url**             | URL to the user’s GitHub profile.                     |
| Team    | **id**              | Unique identifier for the team.                       |
| Team    | **slug**            | Unique team identifier (short name).                  |
| Team    | **name**            | Display name of the team.                             |
| Team    | **privacy**         | Team visibility setting (e.g., "secret" or "visible").|
| Team    | **url**             | URL to the team's GitHub page.                        |
| Commit  | **sha**             | Unique identifier (hash) of the commit.               |
| Commit  | **commit_message**  | Commit message describing the changes.                |
| Commit  | **url**             | URL to view the commit on GitHub.                     |
| External issue | **repository**, **number**, **kind**, **url**, **title** | Where the referencing item lives and what it is (`issue` or `pull_request`). |
| External issue | **state**, **opened_at**, **closed_at**, **merged_at** | From the reference payload. `title`, `state`, `closed_at` and `merged_at` are values at extraction. |

> **Note:** "Committers" do not have user attributes.  

## Event Types  

| Event Type    | Description       |
|---------------|-------------------|
| **All GitHub timeline events**  | [See GithHub documentation for more details.](https://docs.github.com/en/rest/using-the-rest-api/issue-event-types) `line-commented` and `commit-commented` give one event per comment. |
| **Created**   | The opening of an issue or pull request.   |
| **Pushed**    | An update of a pull request's branch, from the repository activity list (`push_records=True`). |

## Event Attributes  

| Event Type        | Attribute                 | Description                           |
|-------------------|---------------------------|---------------------------------------|
| Timeline event    | **author_association**    | Only when available in API response. GitHub computes it when the data is requested, not when the event happened. |
| Labeled, Unlabeled | **label**                | Label name. |
| Reviewed          | **review_state**          | `approved`, `changes_requested` or `commented`: the state the review was submitted with, also when it was dismissed later. |
| Reviewed, Review dismissed | **review_id**    | GitHub's id of the review, which links a dismissal to the review it dismissed. |
| Closed, Merged, Referenced, Reviewed, Head ref force pushed | **commit_id** | SHA of the commit involved. |
| Closed, Reopened  | **state_reason**          | For example `completed`, `not_planned` or `duplicate`, when GitHub provides it. |
| Milestoned, Demilestoned | **milestone**      | Milestone title. |
| Renamed           | **title_from**, **title_to** | The title before and after the rename. |
| Pushed            | **push_type**, **branch**, **before_sha**, **after_sha** | The kind of update, the branch, and its heads before and after. |
| Closed            | **inferred_from**         | `closed_at` when GitHub has no event for the closing of a closed item: the event is added at the item's closing time, without an actor. |

> **Note:** These attributes are taken from timeline events only, never from the issue itself, because the issue's current milestone and state reason describe it at extraction time.

## Event-to-Object Relations  

| Event                                         | Related Object    | Relation                  | Description                                           |
|-----------------------------------------------|-------------------|---------------------------|-------------------------------------------------------|
| Created                                       | Issue or Pull request | **created**           | An issue or pull request was created.                 | 
| Created                                       | User              | **created**               | The user who created the issue or pull request.       |
| Timeline Event                                | Issue or Pull request | **timeline_event**    | The issue or pull request the event belongs to.       |
| Timeline Event                                | User              | **actor**                 | The user who performed the action.                    |
| Review Requested, Review Request Removed      | User              | **requested_reviewer**    | A user was added or removed as a reviewer.            |
| Review Requested, Review Request Removed      | Team              | **requested_team**        | A team was added or removed as a reviewer.            |
| Assigned, Unassigned                          | User              | **assignee**              | A user was assigned to or unassigned from an issue.   |
| Committed                                     | Commit            | **timeline_event**        | A commit was created.                                 |
| Committed                                     | User              | **committer**             | The committer (a git identity).   |
| Referenced                                    | Commit            | **commit**                | The commit that made the reference, when it is extracted. |
| Pushed                                        | Commit            | **head**                  | The commit at the branch head after the update, when it is extracted. |
| Cross-referenced                              | Issue, Pull request or External issue | **source** | The issue or pull request that made the reference. |

> **Note:** actor is not available for the event type `committed`.  

## Object-to-Object Relations  

| Object    | Related Object    | Relation                  | Description                                           |
|-----------|-------------------|---------------------------|-------------------------------------------------------|
| Issue, Pull request | User    | **created**               |                                                       |
| Issue, Pull request | User    | **assignee**              | dynamic, set to `null` when 'Unassigned'              |
| Pull request | User           | **requested_reviewer**    | dynamic, set to `null` when 'Review Request Removed'  |
| Pull request | Team           | **requested_team**        | dynamic, set to `null` when 'Review Request Removed'  |
| Issue, Pull request | Issue, Pull request or External issue | **referenced_by** | at the time of the cross-reference                    |
| External issue | User         | **created**               | the author of the referencing item                    |


For implementation details, you can check the documentation of the code itself in the [GitHub repository](https://github.com/LienBosmans/pystackt/tree/main/src/pystackt/extractors/github).
