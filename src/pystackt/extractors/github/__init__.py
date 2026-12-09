import os                                           # Used to check if directory of quack_database exists, and create it if not.
import duckdb                                       # Used to create DuckDB database file.
import time, math                                   # Used to provide feedback on how long data extraction is taking.
import itertools                                    # Used to read the issue listing in batches.
from datetime import datetime                       # Used to provide feedback on how long data extraction is taking.
from github.GithubException import GithubException  # Used to skip issues instead of failing in case of unexpected GitHub API status response
from types import SimpleNamespace                   # Used to register the accounts of push records for a batch lookup.

from pystackt.utils import (
    _clear_schema
)

from pystackt.extractors.github.get_data import (  # uses the PyGithub Python library to access the GitHub REST API to get the data
    _connect_to_github_repo,
    _get_issues,
    _get_issue_data,
    _get_events,
    _fetch_timeline,
    _register_accounts,
    _reset_profile_cache,
    _reset_completion,
    _completion,
    _get_pull_heads,
    _get_repository_activity,
    _enrich_batch,
    _get_releases,
    _reset_enrichment,
    _enrichment,
    _graphql,
    ADDITION_ERRORS,
    _failure,
    _unavailable
)

from pystackt.extractors.github.class_definitions import ( # defines custom classes to store data (corresponds to final tables)
    _initiate_global_id
)

from pystackt.extractors.github.initiate_types import (    # contains pre-defined event/object/relation (attribute) types
    _initiate_object_types,
    _initiate_object_attributes,
    _initiate_relation_qualifiers
)

from pystackt.extractors.github.map_data import (  # maps the data extracted via API to custom class objects
    _new_object_issue,
    _new_event_created,
    _link_event_to_object,
    _get_object_user, 
    _link_object_to_object, 
    _new_timeline_event,
    _new_object_commit,
    _nested,
    _source_repository,
    _number_from_url,
    _get_object_external_issue,
    _link_cross_reference,
    _apply_title_history,
    _assign_pushes,
    _while_open,
    _map_pushes,
    _parse_time,
    _get_or_create_qualifier,
    _map_details,
    _link_target,
    _new_pull_request_attributes,
    _map_releases,
    _time_at_first_use
)

from pystackt.extractors.github.output_data import (   # converts custom class objects to dataframes (polars)
    _dataframe_to_persistent_duckdb,
    _extract_dataframe
)


def get_github_log(GITHUB_ACCESS_TOKEN:str,repo_owner:str,repo_name:str,
                   max_issues:int,save_after_num_issues:int=5000,
                   quack_db:str="./quack.duckdb",schema:str="main",
                   only_closed:bool=True,push_records:bool=False) -> dict:
    """
    Uses Github access token to extract event data related from issues in specified GitHub repository (`repo_owner`/`repo_name`),
    and store it in a DuckDB database file (`quack_db`). Returns the `max_issues` most recent issues that are currently closed
    (or, with `only_closed=False`, the most recent issues in any state). If max_issues is None, all issues are returned.
    Issues that the listing skips (GitHub's listing leaves out a few) are requested by number. Progress updates will be
    printed every 1% progress and every 5 minutes.

    Issues and pull requests are objects of the types `issue` and `pull_request`, as they have their own lifecycles.
    Besides `author_association`, events keep label names, review states, commit ids, state reasons, milestone titles
    and the titles before and after a rename (see `EXTENDED_EVENT_ATTRIBUTES`). A review keeps the state it was
    submitted with, also when it was dismissed later. An issue's title gets its dated history (the title at opening, then
    every rename). A commit is one object, also when it appears in several pull requests. Every `cross-referenced` event is
    linked to the issue or pull request that made the reference: an extracted `issue` or `pull_request`, or else an
    `external_issue` object (another repository, or not extracted). A `referenced` event is linked (qualifier `commit`) to the commit that
    made the reference when that commit is extracted. A `line-commented` or `commit-commented` record gives one event per
    comment. An issue is stored completely or not at all: if mapping fails halfway, everything created for it is removed
    again.

    GitHub lists at most 310 issue events per item (comments, reviews and cross-references are listed in full).
    The timeline of an item with at least 200 listed issue events is completed with the later events, found through
    GraphQL and taken from REST by id (see `_complete_timeline`). Project (V2) events need the token scope read:project.
    The timeline lists at most 250 commits of a pull request, and a pull request with 250 gets the others from the
    comparison of its base and head (see `_complete_commits`).
    GitHub has no `closed` event for a few closed items: such an item gets one at its closing time, without an actor and
    with the attribute `inferred_from` set to `closed_at` (see `_with_closing`).
    A pull request also gets the reviews that only its review list has (see `_with_review_list`).

    What REST payloads lack is added from GraphQL (see `_enrich_batch`): the details of some events (a board's project,
    status and automation, the other item of links between items, the pull request that closed an issue, issue types,
    a changed target branch), linked or kept as attributes (see `_map_details`), the commands (lines such as `/lgtm`) of
    descriptions, comments and reviews as first written (attribute `commands`), and each pull request's diff at
    extraction (see `_new_pull_request_attributes`, with its branches from the pull request listing). The GitHub App
    through which an event was made is kept (`via_app`). A merged pull request gets a `released` event at the
    publication of the first full release published since the merge that contains its merge commit, and a
    `prereleased` event at the first such prerelease, if one came earlier (see `_get_releases` and `_map_releases`).
    An item for which the additions fail is mapped without them and listed in the summary's `enrichment`
    (`items_without_additions`, see `_enrich_fetched`), and so is an item whose timeline completion or review list
    fails (`completed_timelines.items_not_completed`, `enrichment.review_lists_unavailable`).

    `push_records` (default False) adds the updates of every pull request's branch from the repository's activity
    record (`GET /repos/{owner}/{repo}/activity`), with GitHub's time: `pushed` events with the branch heads before and
    after, linked to the pull request, the account and the commit at the head. Git dates of commits do not say when a
    commit reached GitHub, and these records do. GitHub keeps them only from some date on and only for branches of the
    repository itself (not forks): pull requests outside that coverage get no `pushed` events. Updates made while the
    pull request was closed are left out. It costs one request per 100 pull requests and one per 100 records of the list.

    After the last item, a link whose lookup fails is left out and listed in `links_unresolved`, a failed release
    listing leaves the merges without release events (`enrichment.releases_unavailable`), and the log is stored even
    if a later step fails, before the error is raised. An intermediate save (every `save_after_num_issues` items)
    lacks what is added after the last item: the links to items of the repository, the release events, the commit
    links and the times of first use.

    Returns a summary: the issues skipped because of an error (number -> message), the push record counts, the
    completed timelines (`completed_timelines`), the releases (`releases`), the counts of what GraphQL and the review
    list added and what failed (`enrichment`), and the links not made (`links_unresolved`). What was left out is also
    printed as a warning at the end (see `_warn_of_omissions`).
    """

    # Check if DuckDB database is available first. Don't connect to the database while the script is running!
    print(f"Checking if DuckDB database file {quack_db} is available. New file will be created if it does not exist yet.")

    # Ensure directory exists
    directory = os.path.dirname(quack_db)
    if directory:   # a bare file name is in the working directory
        os.makedirs(directory, exist_ok=True)

    con = duckdb.connect(quack_db)
    con.close()
    print(f"    IMPORTANT! Do not connect to DuckDB database file '{quack_db}' while this script is running!")
    print(f"    (Or, if you like living on the edge, at least disconnect before the script tries writing to it.)")


    # Connect to repository. Its full name as GitHub writes it is the one that payloads use: the name
    # given may differ in case, or be a former name of a renamed repository, which GitHub redirects.
    repo = _connect_to_github_repo(GITHUB_ACCESS_TOKEN,repo_owner,repo_name)
    repository = repo.full_name

    # Initiate global id used to generate unique integer id's
    _initiate_global_id()
    _reset_profile_cache()
    _reset_completion()
    _reset_enrichment()

    # Initiate dictionaries to store data
    object_types = _initiate_object_types()
    object_attributes = _initiate_object_attributes(object_types)
    objects = {}
    object_attribute_values = {}

    existing_users = {} # aditional dictionary used to check if a user already exists as an object
    existing_commits = {}       # sha -> commit object, used to create one object per commit
    issue_objects = {}          # item number -> `issue` or `pull_request` object, to link cross-references within the repository
    pending_commit_links = {}   # event id -> (event, sha, qualifier, description), linked to the commit object after the loop
    external_issues = {}        # url -> external_issue object
    pending_references = {}     # event id -> (event, referenced item's object, source payload), resolved after the loop
    pending_targets = {}        # (event id, qualifier) -> (event, item payload, qualifier), the items that event details refer to
    named = {}                  # (type, key) -> project, issue_type, release or file object
    merges = {}                 # pull request id -> (pull request object, merge commit SHA, time of the merge), for the releases

    event_types = {}
    events = {}
    event_attributes = {}
    event_attribute_values = {}

    relation_qualifiers = _initiate_relation_qualifiers()
    event_to_object = {}
    object_to_object = {}
    event_to_object_attribute_value = {}

    ## Data extraction & mapping        (can be slow because of REST API rate limits)
    print(f"Start extraction of object-centric event data from {max_issues if max_issues is not None else "all"} issues of repository {repo_owner}/{repo_name} using GitHub REST API via PyGitHub library.")
    print("Status updates will be displayed every 1% progress and every 5 minutes. While you wait, you can read about GitHub API rate limits here: https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api")

    # the branches of pull requests (read as far as the extracted items need, see `_PullHeads`), and the updates of
    # branches from the repository activity list, which need the branches of every pull request
    heads = _get_pull_heads(repo)
    pushes = {}
    summary = {'skipped':{}}
    if push_records:
        heads.read_down_to(0)
        activity = _get_repository_activity(repo)
        pushes = _assign_pushes(heads,activity,repository)
        summary['push_records'] = {'activity_records':len(activity),
                                   'first_record':min((r['timestamp'] for r in activity if r.get('timestamp')),default=None),
                                   'pull_requests':len(heads),'pull_requests_with_updates':sum(1 for p in pushes.values() if p),
                                   'pushed':0,'force_push_matched':0}
        print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Push records: {summary['push_records']}")
        _register_accounts({},[SimpleNamespace(raw_data={'actor':r.get('actor')}) for records in pushes.values() for r in records])

    # get list of issues
    issues,num_issues = _get_issues(repo,max_issues,only_closed,summary['skipped'])
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Starting data extraction for approximately {num_issues} issues ...")

    # dictionaries that grow while an issue is mapped, used to undo a partially mapped issue
    growing_tables = [objects,object_attribute_values,existing_users,event_types,events,event_attributes,
                      event_attribute_values,event_to_object,object_to_object,event_to_object_attribute_value,
                      object_types,object_attributes,relation_qualifiers,issue_objects,external_issues,pending_references,
                      pending_commit_links,existing_commits,pending_targets,named,merges]

    print_counter = 0
    perc_done = 0
    seconds_done = 0
    start_time = time.time()
    for issue_data,timeline in _issues_with_timelines(issues,repo):
        issue_number = issue_data.get('number')
        table_sizes = [len(table) for table in growing_tables]

        try:
            # new "issue" or "pull_request" object with attributes
            issue_object = _new_object_issue(issue_data,object_types,objects,object_attributes,object_attribute_values)
            issue_objects[issue_number] = issue_object

            # new "created" event
            created_event = _new_event_created(issue_data,event_types,events,event_attributes,event_attribute_values)

            # link "issue" object to "created" event
            link_create_to_issue = _link_event_to_object(created_event,issue_object,'created',"new issue created",relation_qualifiers,event_to_object)

            # get (or create) "user" object
            user_object = _get_object_user(issue_data.get("user"),existing_users,object_types,objects,object_attributes,object_attribute_values,GITHUB_ACCESS_TOKEN)

            # link "user" object to "created" event
            link_create_to_user = _link_event_to_object(created_event,user_object,'created',"new issue created by",relation_qualifiers,event_to_object)

            # link "user" object to "issue" object
            link_user_to_issue = _link_object_to_object(issue_object,user_object,created_event.timestamp,'created',"created by",relation_qualifiers,object_to_object)

            renames,forced_events,state_changes,base_changes = [],[],[],[]
            # the state each dismissed review was submitted with (its `reviewed` event shows `dismissed` instead)
            submitted_states = {_nested(event.raw_data,'dismissed_review','review_id'):_nested(event.raw_data,'dismissed_review','state')
                                for event in timeline if _nested(event.raw_data,'dismissed_review','state')}
            # timeline events, fetched by _issues_with_timelines (an error while fetching is raised here)
            for timeline_event in timeline:
                timeline_event_data = timeline_event.raw_data
                if timeline_event_data.get('event') == 'reviewed' and timeline_event_data.get('id') in submitted_states:
                    timeline_event_data = dict(timeline_event_data,state=submitted_states[timeline_event_data['id']])

                # new event (type determined by timeline_event_data) and user data related to the event
                new_event,event_user_data = _new_timeline_event(issue_object,timeline_event_data,event_types,events,event_attributes,event_attribute_values,return_user_data=True)

                if new_event is not None:
                    # link "issue" object to new event
                    _link_event_to_object(new_event,issue_object,'timeline_event',new_event.event_type_description,relation_qualifiers,event_to_object)

                    if new_event.event_type_description == 'renamed':
                        renames.append((new_event.timestamp,_nested(timeline_event_data,'rename','from'),_nested(timeline_event_data,'rename','to')))
                    if new_event.event_type_description == 'head_ref_force_pushed':
                        forced_events.append(new_event)
                    if new_event.event_type_description in ('closed','reopened'):
                        state_changes.append((_parse_time(new_event.timestamp),new_event.event_type_description))
                    if new_event.event_type_description == 'referenced' and timeline_event_data.get('commit_id'):
                        pending_commit_links[new_event.id] = (new_event,timeline_event_data['commit_id'],'commit',"commit that made the reference")
                    if new_event.event_type_description == 'merged' and timeline_event_data.get('commit_id'):
                        merges[issue_object.id] = (issue_object,timeline_event_data['commit_id'],new_event.timestamp)
                    if timeline_event_data.get('details'):
                        _map_details(new_event,timeline_event_data,pending_targets,named,object_types,objects,object_attributes,
                                     object_attribute_values,relation_qualifiers,event_to_object)
                        if new_event.event_type_description in ('base_ref_changed','automatic_base_change_succeeded'):
                            base_changes.append((new_event.timestamp,timeline_event_data['details'].get('base_from'),
                                                 timeline_event_data['details'].get('base_to')))

                    source = _nested(timeline_event_data,'source','issue')
                    if new_event.event_type_description == "cross-referenced" and source:
                        if (_source_repository(source) or '').lower() == repository.lower():
                            # the referencing item may be extracted later (items are processed newest first)
                            pending_references[new_event.id] = (new_event,issue_object,source)
                        else:
                            source_object = _get_object_external_issue(source,external_issues,object_types,objects,object_attributes,
                                                                       object_attribute_values,existing_users,relation_qualifiers,
                                                                       object_to_object,GITHUB_ACCESS_TOKEN)
                            _link_cross_reference(new_event,issue_object,source_object,relation_qualifiers,event_to_object,object_to_object)

                    if new_event.event_type_description == "committed":
                        # create new commit object
                        commit_object = _new_object_commit(timeline_event_data,object_types,objects,object_attributes,object_attribute_values,existing_commits)

                        # link "commit" object to new event
                        _link_event_to_object(new_event,commit_object,'timeline_event',new_event.event_type_description,relation_qualifiers,event_to_object)

                    for key,value in event_user_data.items():
                        if value is not None:
                            if key == 'requested_team': # user and team are different object types, but used similarly which is why they are lumped together as users here
                                event_user_object = _get_object_user(value,existing_users,object_types,objects,object_attributes,object_attribute_values,GITHUB_ACCESS_TOKEN,is_team=True)
                            else:
                                event_user_object = _get_object_user(value,existing_users,object_types,objects,object_attributes,object_attribute_values,GITHUB_ACCESS_TOKEN,is_team=False)
                            
                            if event_user_object is not None:
                                # link "event" to "user", using "key" as relation qualifier
                                _link_event_to_object(new_event,event_user_object,key,key,relation_qualifiers,event_to_object)

                                if key in ('requested_reviewer','requested_team') and new_event.event_type_description == 'review_requested':
                                    # link "issue" to "user" as requested_reviewer/requested_team
                                    _link_object_to_object(issue_object,event_user_object,new_event.timestamp,key,key,relation_qualifiers,object_to_object)
                                elif key in ('requested_reviewer','requested_team') and new_event.event_type_description == 'review_request_removed':
                                    # remove "requested_reviewer"/"requested_team" link between "issue" and "user"
                                    _link_object_to_object(issue_object,event_user_object,new_event.timestamp,key,None,relation_qualifiers,object_to_object)
                                elif key == 'assignee' and new_event.event_type_description == 'assigned':
                                    # link "issue" to "user" as assignee
                                    _link_object_to_object(issue_object,event_user_object,new_event.timestamp,key,key,relation_qualifiers,object_to_object)
                                elif key == 'assignee' and new_event.event_type_description == 'unassigned':
                                    # remove "assignee" link between "issue" and "user"
                                    _link_object_to_object(issue_object,event_user_object,new_event.timestamp,key,None,relation_qualifiers,object_to_object)
        
            if renames:
                _apply_title_history(issue_object,renames,object_attributes,object_attribute_values)
            if issue_object.object_type_description == 'pull_request':
                heads.read_down_to(issue_number)
                _new_pull_request_attributes(issue_object,issue_data,heads.get(issue_number) or {},base_changes,named,object_types,
                                             objects,object_attributes,object_attribute_values,relation_qualifiers,object_to_object)
            records = _while_open(pushes.get(issue_number,[]),state_changes)
            if records:
                counts = _map_pushes(issue_object,records,forced_events,pending_commit_links,existing_users,event_types,
                                     events,event_attributes,event_attribute_values,object_types,objects,object_attributes,
                                     object_attribute_values,relation_qualifiers,event_to_object,GITHUB_ACCESS_TOKEN)
                for key,value in counts.items():
                    summary['push_records'][key] += value

        except GithubException as e:
            _undo_partial_issue(growing_tables,table_sizes)
            summary['skipped'][issue_number] = f"GitHub error: {e}"
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: Skipping issue #{issue_number} due to GitHub error: {e}")
            continue

        except Exception as e:
            _undo_partial_issue(growing_tables,table_sizes)
            summary['skipped'][issue_number] = f"unexpected error: {e}"
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: Skipping issue #{issue_number} due to unexpected error while processing: {e}")
            continue

        # keep user informed about progress
        print_counter += 1
        prev_perc_done = perc_done
        perc_done = print_counter/num_issues

        prev_seconds_done = seconds_done
        seconds_done = time.time() - start_time

        bool_print = (
            print_counter == 1 # always print first time
            or math.floor(perc_done*100) > math.floor(prev_perc_done*100) # print every 1% progress
            or math.floor(seconds_done/(60*5)) > math.floor(prev_seconds_done/(60*5)) # print every 5 minutes
        )
        
        if bool_print: 
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Extracting and mapping data for issue #{issue_number} done ...{round(100*perc_done,1)}% (about {round(seconds_done/perc_done - seconds_done,1)}s remaining)")

        # Save results intermediately
        if print_counter % save_after_num_issues == 0:
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Starting intermediate save process...")

            _store_result(
                object_types=object_types,
                objects=objects,
                object_attributes=object_attributes,
                object_attribute_values=object_attribute_values,
                event_types=event_types,
                events=events,
                event_attributes=event_attributes,
                event_attribute_values=event_attribute_values,
                relation_qualifiers=relation_qualifiers,
                event_to_object=event_to_object,
                object_to_object=object_to_object,
                event_to_object_attribute_value=event_to_object_attribute_value,
                repo_owner=repo_owner,
                repo_name=repo_name,
                quack_db=quack_db,
                schema=schema
            )

    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Data extraction done! (Final percentage can differ from 100% since it's calculated based on the initial estimate of the number of issues.)")

    # After the last item. A request that fails here leaves out only what it was for (an unresolved link, listed in
    # `links_unresolved`, or the releases), and everything mapped is stored even if something else fails.
    summary['links_unresolved'] = {}
    try:
        # cross-references made by items of this repository: link to the extracted item, or to an external_issue object
        def link_reference(new_event,issue_object,source):
            number = source.get('number') or _number_from_url(source.get('html_url'))
            source_object = issue_objects.get(number)
            if source_object is None:
                source_object = _get_object_external_issue(source,external_issues,object_types,objects,object_attributes,
                                                           object_attribute_values,existing_users,relation_qualifiers,
                                                           object_to_object,GITHUB_ACCESS_TOKEN)
            _link_cross_reference(new_event,issue_object,source_object,relation_qualifiers,event_to_object,object_to_object)

        for new_event,issue_object,source in pending_references.values():
            _or_listed(growing_tables,summary['links_unresolved'],f"{new_event.id} source",
                       link_reference,new_event,issue_object,source)

        # the items that event details refer to: the extracted item, or an external_issue object
        for new_event,target,qualifier in pending_targets.values():
            _or_listed(growing_tables,summary['links_unresolved'],f"{new_event.id} {qualifier}",
                       _link_target,new_event,target,qualifier,repository,issue_objects,external_issues,object_types,objects,
                       object_attributes,object_attribute_values,existing_users,relation_qualifiers,event_to_object,
                       object_to_object,GITHUB_ACCESS_TOKEN)

        # merged pull requests get the first release that contains their merge commit, of the releases published since
        # the earliest merge (see `_get_releases`)
        merged_since = min((_parse_time(merged_at) for _,_,merged_at in merges.values()),default=None)
        try:
            releases = _get_releases(repo,merged_since)
        except ADDITION_ERRORS as e:
            releases = []
            _enrichment['releases_unavailable'] = _failure(e)
        summary['releases'] = dict(_map_releases(releases,merges,named,event_types,events,event_attributes,event_attribute_values,
                                                 object_types,objects,object_attributes,object_attribute_values,relation_qualifiers,
                                                 event_to_object),published=len(releases))
        _time_at_first_use(named,events,event_to_object,object_to_object,object_attribute_values,relation_qualifiers)

        # `referenced` events get the commit that made the reference, and `pushed` events the commit at the branch head.
        # Linked only when that commit is one of the extracted commits (of any item, hence after the loop).
        for new_event,sha,qualifier,description in pending_commit_links.values():
            commit_object = existing_commits.get(sha)
            if commit_object is not None:
                _get_or_create_qualifier(qualifier,relation_qualifiers)
                _link_event_to_object(new_event,commit_object,qualifier,description,relation_qualifiers,event_to_object)
        if push_records:
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Push records: {summary['push_records']['pushed']} pushed events, "
                  f"{summary['push_records']['force_push_matched']} force-pushes matched to the timeline's head_ref_force_pushed events.")
    finally:
        ## Store the result (includes print statements)
        _store_result(
            object_types=object_types,
            objects=objects,
            object_attributes=object_attributes,
            object_attribute_values=object_attribute_values,
            event_types=event_types,
            events=events,
            event_attributes=event_attributes,
            event_attribute_values=event_attribute_values,
            relation_qualifiers=relation_qualifiers,
            event_to_object=event_to_object,
            object_to_object=object_to_object,
            event_to_object_attribute_value=event_to_object_attribute_value,
            repo_owner=repo_owner,
            repo_name=repo_name,
            quack_db=quack_db,
            schema=schema
        )
    _enrichment['branches_unavailable'] = heads.error

    # timelines that may have reached GitHub's limit on listed issue events, completed (see `_complete_timeline`)
    summary['completed_timelines'] = dict(_completion,items_completed=sorted(_completion['items_completed']),
                                          events_added=dict(_completion['events_added']),
                                          types_unavailable=sorted(_completion['types_unavailable']))
    summary['enrichment'] = dict(_enrichment,events_with_details=dict(_enrichment['events_with_details']),
                                 events_without_details=dict(_enrichment['events_without_details']))
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Completed timelines: {summary['completed_timelines']['items_completed']}, "
          f"events added: {summary['completed_timelines']['events_added']}")
    _warn_of_omissions(summary)
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    All done!")
    return summary


def _warn_of_omissions(summary:dict) -> None:
    """Prints what was left out because a request failed, as listed in the summary."""

    enrichment,completion = summary['enrichment'],summary['completed_timelines']
    listed = [('Items mapped without the GraphQL additions',enrichment['items_without_additions']),
              ('Items whose timeline was not completed',completion['items_not_completed']),
              ('Pull requests without the reviews that only the review list has',enrichment['review_lists_unavailable']),
              ('Links to items not made',summary['links_unresolved']),
              ('Releases whose comparison GitHub cut at 10,000 commits',enrichment['releases_capped'])]
    for what,failures in listed:
        if failures:
            key,message = next(iter(failures.items()))
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: {what}: {len(failures)} (see the summary), "
                  f"the first ({key}): {message}")
    for what,message in [('No released or prereleased events, the release listing failed',enrichment['releases_unavailable']),
                         ('Pull requests left without branches, the pull request listing failed',enrichment['branches_unavailable'])]:
        if message:
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: {what}: {message}")
    if enrichment['refused_for_scope']:
        print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: GraphQL refused for lack of a token scope (such as "
              f"read:project), and the event details leave out: {', '.join(enrichment['refused_for_scope'])}")


def _store_result(object_types:dict,object_attributes:dict,objects:dict,object_attribute_values:dict,
                  event_types:dict,event_attributes:dict,events:dict,event_attribute_values:dict,
                  relation_qualifiers:dict,event_to_object:dict,object_to_object:dict,event_to_object_attribute_value:dict,
                  repo_owner:str,repo_name:str,quack_db:str="./quack.duckdb",schema:str="main") -> None:
    """Stores all tables in `schema` of `quack_db`."""
    ## Store the result
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Saving object-centric event data extracted from {repo_owner}/{repo_name} to DuckDB database file {quack_db}, schema {schema}.")
    tables_to_store = [['object_types',object_types],
                    ['object_attributes',object_attributes],
                    ['objects',objects],
                    ['object_attribute_values',object_attribute_values],
                    ['event_types',event_types],
                    ['events',events],
                    ['event_attributes',event_attributes],
                    ['event_attribute_values',event_attribute_values],
                    ['relation_qualifiers',relation_qualifiers],
                    ['event_to_object',event_to_object],
                    ['object_to_object',object_to_object],
                    ['event_to_object_attribute_value',event_to_object_attribute_value],
                    ]
    
    _clear_schema(quack_db,schema)

    # One connection for the whole save. Re-opening the file for every table can fail on Windows when another
    # process (for example a virus scanner) briefly holds the file that was just closed.
    with duckdb.connect(quack_db) as con:
        for tbl in tables_to_store:
            _dataframe_to_persistent_duckdb(
                df_records=_extract_dataframe(tbl[1]),
                table_name=tbl[0],
                duckdb_file_name=quack_db,
                schema_name=schema,
                con=con
                )
            print(f"    Table {tbl[0]} ({len(tbl[1])} records) done.")


# Number of items whose timelines are fetched before the first of them is mapped. The accounts that appear in
# these items are then looked up in one request per 100 accounts instead of one request per account.
LOOKAHEAD = 100


def _issues_with_timelines(issues,repo,lookahead:int=LOOKAHEAD):
    """Yields `(issue_data, timeline)` in listing order. The timelines of the next `lookahead` items are
    fetched first, one request at a time, what their REST payloads lack is added (see `_enrich_fetched`), and their
    accounts are registered for a batch lookup of their profiles (see `_get_user_data`). Mapping, and therefore every
    id, follows the listing order."""

    iterator = iter(issues)
    while True:
        batch = list(itertools.islice(iterator,lookahead))
        if not batch:
            return
        batch_data = [_get_issue_data(issue) for issue in batch]
        timelines = [_fetch_timeline(_get_events,issue) for issue in batch]
        _enrich_fetched(repo,[(issue_data,timeline) for issue_data,timeline in zip(batch_data,timelines) if timeline.error is None])
        for issue_data,timeline in zip(batch_data,timelines):   # an error of the fetch is raised when the item is mapped
            _register_accounts(issue_data,timeline.received())
        yield from zip(batch_data,timelines)


def _enrich_fetched(repo,fetched:list) -> None:
    """Adds what the REST payloads of the fetched items (`[(issue_data, timeline)]`) lack (see `_enrich_batch`), for all
    of them at once. If that fails, it is added item by item. An item for which it fails with an error of GitHub, of
    the network or of GraphQL is mapped without it and listed in `_enrichment['items_without_additions']`. Another
    error, such as a fault in the code, is kept as the error of the item's timeline, so that the item is skipped.
    When an item fails because GitHub could not be reached (after the repeats, see RETRY_BACKOFF), one small query
    tells whether GraphQL answers at all, and if it does not, the remaining items are mapped without the additions
    too, so that an outage costs the repeats of three queries per batch instead of one per item."""

    def payloads(items):
        return [(issue_data,[event.raw_data for event in timeline.received()]) for issue_data,timeline in items]

    try:
        _enrich_batch(repo,payloads(fetched))
        return
    except Exception:
        pass
    for place,(issue_data,timeline) in enumerate(fetched):
        try:
            _enrich_batch(repo,payloads([(issue_data,timeline)]))
        except ADDITION_ERRORS as e:
            _enrichment['items_without_additions'][issue_data['number']] = _failure(e)
            if _unavailable(e) and not _graphql_answers(repo):
                for later,_ in fetched[place + 1:]:
                    _enrichment['items_without_additions'][later['number']] = _failure(e)
                return
        except Exception as e:
            timeline.error = e


def _graphql_answers(repo) -> bool:
    """Whether GraphQL answers the smallest query (the token's rate limit)."""
    try:
        _graphql(repo._requester,'{ rateLimit { remaining resetAt } }',{})
        return True
    except ADDITION_ERRORS:
        return False


def _undo_partial_issue(growing_tables:list,table_sizes:list) -> None:
    """Removes every record added after `table_sizes` were taken (dictionaries keep insertion order).
    Used when mapping an issue fails halfway, so that no issue is stored with a truncated timeline."""

    for table,size in zip(growing_tables,table_sizes):
        for key in list(table)[size:]:
            del table[key]

    return None


def _or_listed(growing_tables:list,failures:dict,key:str,action,*arguments) -> None:
    """Runs `action(*arguments)`. If it fails with an error of GitHub, of the network or of GraphQL, what it added is
    removed again (see `_undo_partial_issue`) and `failures[key]` gives the error."""

    table_sizes = [len(table) for table in growing_tables]
    try:
        action(*arguments)
    except ADDITION_ERRORS as e:
        _undo_partial_issue(growing_tables,table_sizes)
        failures[key] = _failure(e)
