# 🗺️ Overview of `get_github_log` output

## Object Types  

| Object Type   | Description                               |
|---------------|-------------------------------------------|
| **Issue**     | Includes both pull requests and issues.   |
| **User**      | GitHub user accounts and commit authors.  |
| **Team**      | Represents GitHub teams.                  |
| **Commit**    | Represents individual commits, one object per commit (sha), also when a commit appears in several pull requests (`deduplicate_commits=True`). |
| **External issue** | An issue or pull request outside the extraction (another repository, or not extracted) that references an extracted issue (`link_cross_references=True`). |

> **Note:** Commits are often not linked to a GitHub user account. In such cases, the committer's name is used instead of an unique user ID, which may result in multiple user objects for the same person.  

## Object Attributes  

| Object  | Attribute           | Description                                           |
|---------|---------------------|-------------------------------------------------------|
| Issue   | **number**          | Unique identifier for the issue or pull request.      |
| Issue   | **title**           | Title of the issue or pull request.                   |
| Issue   | **timeline_url**    | URL to the timeline of events related to the issue.   |
| User    | **id**              | Unique identifier for the user.                       |
| User    | **login**           | GitHub username of the user.                          |
| User    | **type**            | Type of user (e.g., "User" or "Bot").                 |
| User    | **url**             | URL to the user’s GitHub profile.                     |
| Team    | **slug**            | Unique team identifier (short name).                  |
| Team    | **name**            | Display name of the team.                             |
| Team    | **privacy**         | Team visibility setting (e.g., "secret" or "visible").|
| Team    | **url**             | URL to the team's GitHub page.                        |
| Commit  | **sha**             | Unique identifier (hash) of the commit.               |
| Commit  | **commit_message**  | Commit message describing the changes.                |
| Commit  | **url**             | URL to view the commit on GitHub.                     |
| External issue | **repository**, **number**, **kind**, **url**, **title** | Where the referencing item lives and what it is (`issue` or `pull_request`). |
| External issue | **state**, **opened_at**, **closed_at**, **merged_at** | From the reference payload; state and closing time as seen at extraction time. |

> **Note:** "Committers" do not have user attributes.  

## Event Types  

| Event Type    | Description       |
|---------------|-------------------|
| **All GitHub timeline events** (except `line-commented`)  | [See GithHub documentation for more details.](https://docs.github.com/en/rest/using-the-rest-api/issue-event-types) |
| **Created**   | For new issues.   |

## Event Attributes  

| Event Type        | Attribute                 | Description                           |
|-------------------|---------------------------|---------------------------------------|
| Timeline event    | **author_association**    | Only when available in API response. GitHub computes it when the data is requested, not when the event happened. |
| Labeled, Unlabeled | **label**                | Label name (`extended_attributes=True`). |
| Reviewed          | **review_state**          | `approved`, `changes_requested`, `commented` or `dismissed` (`extended_attributes=True`). |
| Cross-referenced  | **source_issue**          | URL of the issue or pull request that mentions this one, in any repository (`extended_attributes=True`). |
| Closed, Referenced, Merged | **commit_id**    | SHA of the commit involved (`extended_attributes=True`). |
| Closed, Reopened  | **state_reason**          | For example `completed`, `not_planned`, `duplicate`, when GitHub provides it (`extended_attributes=True`). |
| Milestoned, Demilestoned | **milestone**      | Milestone title (`extended_attributes=True`). |

> **Note:** The extended attributes are taken from timeline events only, never from the issue itself, because the issue's current milestone and state reason describe it at extraction time.

## Event-to-Object Relations  

| Event                                         | Related Object    | Relation                  | Description                                           |
|-----------------------------------------------|-------------------|---------------------------|-------------------------------------------------------|
| Created                                       | Issue             | **created**               | An issue or pull request was created.                 | 
| Created                                       | User              | **created by**            | The user who created the issue or pull request.       |
| Timeline Event                                | User              | **actor**                 | The user who performed the action.                    |
| Review Requested, Review Request Removed      | User              | **requested_reviewer**    | A user was added or removed as a reviewer.            |
| Review Requested, Review Request Removed      | Team              | **requested_team**        | A team was added or removed as a reviewer.            |
| Assigned, Unassigned                          | User              | **assignee**              | A user was assigned to or unassigned from an issue.   |
| Committed                                     | Commit            | **committed**             | A commit was created.                                 |
| Cross-referenced                              | Issue or External issue | **source**          | The issue or pull request that made the reference (`link_cross_references=True`). |

> **Note:** actor is not available for the event type `committed`.  

## Object-to-Object Relations  

| Object    | Related Object    | Relation                  | Description                                           |
|-----------|-------------------|---------------------------|-------------------------------------------------------|
| Issue     | User              | **created by**            |                                                       |
| Issue     | User              | **requested_reviewer**    | dynamic, set to `null` when 'Review Request Removed'  |
| Issue     | Team              | **requested_team**        | dynamic, set to `null` when 'Review Request Removed'  |
| Issue     | Issue or External issue | **referenced_by**   | at the time of the cross-reference (`link_cross_references=True`) |
| External issue | User         | **created**               | the author of the referencing item                    |


For implementation details, you can check the documentation of the code itself in the [GitHub repository](https://github.com/LienBosmans/pystackt/tree/main/src/pystackt/extractors/github).
