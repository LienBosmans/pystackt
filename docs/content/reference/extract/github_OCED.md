# 🗺️ Overview of `get_github_log` output

## Object Types  

| Object Type   | Description                               |
|---------------|-------------------------------------------|
| **Issue**     | An issue.                                 |
| **Pull request** | A pull request. GitHub's REST API gives it as an issue with a `pull_request` field. |
| **User**      | GitHub user accounts and commit authors.  |
| **Team**      | Represents GitHub teams.                  |
| **Commit**    | Represents individual commits, one object per commit (sha), also when a commit appears in several pull requests. |
| **External issue** | An issue or pull request outside the extraction (another repository, or not extracted) that references an extracted issue or pull request, or that an event of one refers to. |
| **Project**   | A GitHub project (board) that a board event refers to. |
| **Issue type** | An issue type that an issue type event sets, changes or removes. |
| **Release**   | A published release, linked from the `released` or `prereleased` events of the pull requests it was the first of its kind to contain. |
| **File**      | A file that one or more pull requests changed, in their diff at extraction. |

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
| Pull request | **head_branch**, **base_branch** | The branch it was opened from and its target branch (at opening, then after each change), as named at extraction. |
| Pull request | **from_fork**      | `true` if its branch is in a fork. |
| Pull request | **additions**, **deletions**, **changed_files** | Its diff at extraction. |
| Project | **number**, **title**, **url** | The project's number, its title at extraction and its address. |
| Issue type | **name**          | The type's name at extraction. |
| Release | **tag**, **url**, **prerelease** | The release's tag and address, and whether it is a prerelease (such as an alpha or a release candidate). |
| File    | **path**             | Path of the file in the repository. |

> **Note:** "Committers" do not have user attributes.  

## Event Types  

| Event Type    | Description       |
|---------------|-------------------|
| **All GitHub timeline events**  | [See GithHub documentation for more details.](https://docs.github.com/en/rest/using-the-rest-api/issue-event-types) `line-commented` and `commit-commented` give one event per comment. |
| **Created**   | The opening of an issue or pull request.   |
| **Pushed**    | An update of a pull request's branch, from the repository activity list (`push_records=True`). |
| **Released**  | The publication of the first full release (not a prerelease) that contains a merged pull request's merge commit. |
| **Prereleased** | The publication of the first release that contains a merged pull request's merge commit, when that is a prerelease. |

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
| Created, Commented, Reviewed | **commands**  | The command lines (such as `/lgtm`) of the text as first written, one per line. |
| Any               | **via_app**               | The GitHub App through which the event was made. |
| Project v2 item status changed | **status_from**, **status_to** | The status before and after. |
| Project (V2) events | **automated**           | `true` if the project's own automation made the change. |
| Base ref changed, Automatic base change succeeded | **base_from**, **base_to** | The target branch before and after. |

> **Note:** These attributes are taken from timeline events only, never from the issue itself, because the issue's current milestone and state reason describe it at extraction time. The `created` event gets only `commands` and `via_app`.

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
| Project (V2) events                           | Project           | **project**               | The project. |
| Issue type added, changed, removed            | Issue type        | **issue_type**, **previous_issue_type** | The type set or removed, and the type before a change. |
| Connected, Disconnected                       | Issue, Pull request or External issue | **linked** | The other item. |
| Sub-issue, parent-issue, blocking and blocked-by events | Issue or External issue | **sub_issue**, **parent**, **blocking**, **blocked_by** | The other issue. |
| Marked as duplicate, Unmarked as duplicate    | Issue, Pull request or External issue | **canonical**, **duplicate** | The original (on the duplicate), or the duplicate (on the original). |
| Closed                                        | Pull request, Issue or External issue | **closer**, **duplicate_of** | The pull request whose merge closed the issue, and the original of an issue closed as a duplicate. |
| Released, Prereleased                         | Pull request, Release | **timeline_event**, **release** | The pull request and the release. |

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
| Pull request | File           | **changed**               | a file of its diff at extraction                      |


For implementation details, you can check the documentation of the code itself in the [GitHub repository](https://github.com/LienBosmans/pystackt/tree/main/src/pystackt/extractors/github).
