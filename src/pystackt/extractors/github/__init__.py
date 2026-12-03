import os                                           # Used to check if directory of quack_database exists, and create it if not.
import duckdb                                       # Used to create DuckDB database file.                   
import time, math                                   # Used to provide feedback on how long data extraction is taking.
import itertools                                    # Used to read the issue listing in batches.
from concurrent.futures import ThreadPoolExecutor   # Used to fetch timelines ahead (prefetch_workers > 0).
from datetime import datetime                       # Used to provide feedback on how long data extraction is taking.
from github.GithubException import GithubException  # Used to skip issues instead of failing in case of unexpected GitHub API status response
import functools, gc                                # Used to run the cyclic garbage collector less often while mapping.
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
    _issue_for_thread,
    _register_accounts,
    _reset_profile_cache,
    _get_pull_heads,
    _get_repository_activity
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
    _map_pushes,
    _get_or_create_qualifier
)

from pystackt.extractors.github.output_data import (   # converts custom class objects to dataframes (polars)
    _dataframe_to_persistent_duckdb,
    _append_dataframe_to_duckdb,
    _extract_dataframe
)

# Gen-0 threshold of Python's cyclic garbage collector during an extraction (Python's default is 700).
GC_THRESHOLD = 100_000

def _fewer_gc_passes(function):
    """Runs `function` with a higher gen-0 threshold for the cyclic garbage collector, restored afterwards.
    An extraction creates hundreds of thousands of long-lived records but no reference cycles; with the default
    threshold the collector runs every 700 new objects and keeps traversing all records made so far. Garbage cycles
    are still collected, only less often. A collector that was switched off (threshold 0) is left off."""

    @functools.wraps(function)
    def wrapper(*args,**kwargs):
        threshold = gc.get_threshold()
        if threshold[0]:
            gc.set_threshold(max(threshold[0],GC_THRESHOLD),*threshold[1:])
        try:
            return function(*args,**kwargs)
        finally:
            gc.set_threshold(*threshold)

    return wrapper


@_fewer_gc_passes
def get_github_log(GITHUB_ACCESS_TOKEN:str,repo_owner:str,repo_name:str,
                   max_issues:int,save_after_num_issues:int=5000,
                   quack_db:str="./quack.duckdb",schema:str="main",
                   only_closed:bool=True,extended_attributes:bool=True,deduplicate_commits:bool=True,
                   link_cross_references:bool=True,prefetch_workers:int=0,push_records:bool=False):
    """
    Uses Github access token to extract event data related from issues in specified GitHub repository (`repo_owner`/`repo_name`),
    and store it in a DuckDB database file (`quack_db`). Returns the `max_issues` most recent issues that are currently closed
    (or, with `only_closed=False`, the most recent issues in any state). If max_issues is None, all issues are returned.
    Progress updates will be printed every 1% progress and every 5 minutes.

    `extended_attributes` keeps label names, review states, cross-reference sources, commit ids, state reasons and
    milestone titles as event attributes (see `EXTENDED_EVENT_ATTRIBUTES`). `deduplicate_commits` creates one commit
    object per sha, also when the same commit appears in several issues. `link_cross_references` links every
    `cross-referenced` event to the issue or pull request that made the reference: an extracted `issue`, or else an
    `external_issue` object (another repository, or not extracted). Set all three to False to reproduce the output
    of PyStack't 0.1.0. With `extended_attributes`, a `renamed` event also keeps the titles before and after
    (`title_from`, `title_to`), an issue's title gets its dated history (the title at opening, then every rename), and a
    `referenced` event is linked (qualifier `commit`) to the commit that made the reference when that commit is extracted.
    An issue is stored completely or not at all: if mapping fails halfway, everything created for it is removed again.

    `push_records` (default False) adds the updates of every pull request's branch from the repository's activity
    record (`GET /repos/{owner}/{repo}/activity`), with GitHub's time: `pushed` events with the branch heads before and
    after, linked to the pull request, the account and the commit at the head. Git dates of commits do not say when a
    commit reached GitHub; these records do. GitHub keeps them only from some date on and only for branches of the
    repository itself (not forks): pull requests outside that coverage get no `pushed` events. It costs one request per
    100 pull requests and one per 100 activity records.

    `prefetch_workers` (default 0) is the number of threads that fetch timelines ahead of mapping. With 0, requests
    are sent one at a time, as GitHub recommends. With 2 or 3, small extractions finish sooner; the output is the
    same, because items are still mapped one by one in listing order. GitHub's secondary rate limits allow at most
    100 concurrent requests and 900 REST points per minute; the hourly limit (5,000 requests for a personal token)
    is not raised, so a large extraction gains little once that limit is reached.
    """

    # Check if DuckDB database is available first. Don't connect to the database while the script is running!
    print(f"Checking if DuckDB database file {quack_db} is available. New file will be created if it does not exist yet.")

    # Ensure directory exists
    directory = os.path.dirname(quack_db)
    os.makedirs(directory, exist_ok=True)

    con = duckdb.connect(quack_db)
    con.close()
    print(f"    IMPORTANT! Do not connect to DuckDB database file '{quack_db}' while this script is running!")
    print(f"    (Or, if you like living on the edge, at least disconnect before the script tries writing to it.)")


    # Connect to repository
    repo = _connect_to_github_repo(GITHUB_ACCESS_TOKEN,repo_owner,repo_name)

    # Initiate global id used to generate unique integer id's
    _initiate_global_id()
    _reset_profile_cache()

    # Initiate dictionaries to store data
    object_types = _initiate_object_types()
    object_attributes = _initiate_object_attributes(object_types)
    objects = {}
    object_attribute_values = {}

    existing_users = {} # aditional dictionary used to check if a user already exists as an object
    existing_commits = {} if deduplicate_commits else None # sha -> commit object, used to create one object per commit
    issue_objects = {}          # issue number -> issue object, to link cross-references within the repository
    pending_commit_links = {}   # event id -> (event, sha, qualifier, description), linked to the commit object after the loop
    external_issues = {}        # url -> external_issue object
    pending_references = {}     # event id -> (event, referenced issue object, source payload), resolved after the loop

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

    # the branch updates of pull requests, from the repository's activity record
    pushes = {}
    if push_records:
        heads = _get_pull_heads(repo)
        activity = _get_repository_activity(repo)
        pushes = _assign_pushes(heads,activity,f"{repo_owner}/{repo_name}")
        first = min((r['timestamp'] for r in activity if r.get('timestamp')),default=None)
        print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Push records: {len(activity)} activity records from {first}; "
              f"{sum(1 for p in pushes.values() if p)} of {len(heads)} pull requests have branch updates.")
        _register_accounts({},[SimpleNamespace(raw_data={'actor':r.get('actor')}) for records in pushes.values() for r in records])
    push_counts = {'pushed':0,'force_push_matched':0}

    # get list of issues
    issues,num_issues = _get_issues(repo,max_issues,only_closed)
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Starting data extraction for approximately {num_issues} issues ...")

    # dictionaries that grow while an issue is mapped; used to undo a partially mapped issue
    growing_tables = [objects,object_attribute_values,existing_users,event_types,events,event_attributes,
                      event_attribute_values,event_to_object,object_to_object,event_to_object_attribute_value,
                      object_types,object_attributes,relation_qualifiers,issue_objects,external_issues,pending_references,
                      pending_commit_links]
    if existing_commits is not None:
        growing_tables.append(existing_commits)

    saved = {} # number of records of every table already stored by an intermediate save (see `_store_result`)

    print_counter = 0
    perc_done = 0
    seconds_done = 0
    start_time = time.time()
    for issue,issue_data,timeline in _issues_with_timelines(issues,workers=prefetch_workers,github_access_token=GITHUB_ACCESS_TOKEN):
        issue_number = issue_data.get('number')
        table_sizes = [len(table) for table in growing_tables]

        try:
            # new "issue" object with attributes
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

            renames,forced_events = [],[]
            # timeline events (fetched by _issues_with_timelines; an error while fetching is raised here)
            for timeline_event in timeline:
                timeline_event_data = timeline_event.raw_data

                # new event (type determined by timeline_event_data) and user data related to the event
                new_event,event_user_data = _new_timeline_event(issue_object,timeline_event_data,event_types,events,event_attributes,event_attribute_values,return_user_data=True,extended_attributes=extended_attributes)

                if new_event is not None:
                    # link "issue" object to new event
                    _link_event_to_object(new_event,issue_object,'timeline_event',new_event.event_type_description,relation_qualifiers,event_to_object)

                    if extended_attributes and new_event.event_type_description == 'renamed':
                        renames.append((new_event.timestamp,_nested(timeline_event_data,'rename','from'),_nested(timeline_event_data,'rename','to')))
                    if new_event.event_type_description == 'head_ref_force_pushed':
                        forced_events.append(new_event)
                    if (extended_attributes and existing_commits is not None and new_event.event_type_description == 'referenced'
                            and timeline_event_data.get('commit_id')):
                        pending_commit_links[new_event.id] = (new_event,timeline_event_data['commit_id'],'commit',"commit that made the reference")

                    source = _nested(timeline_event_data,'source','issue')
                    if link_cross_references and new_event.event_type_description == "cross-referenced" and source:
                        if _source_repository(source) == f"{repo_owner}/{repo_name}":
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
                            if key in ('requested_team'): # user and team are different object types, but used similarly which is why they are lumped together as users here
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
            if pushes.get(issue_number):
                counts = _map_pushes(issue_object,pushes[issue_number],forced_events,
                                     pending_commit_links if existing_commits is not None else None,existing_users,event_types,
                                     events,event_attributes,event_attribute_values,object_types,objects,object_attributes,
                                     object_attribute_values,relation_qualifiers,event_to_object,GITHUB_ACCESS_TOKEN)
                for key,value in counts.items():
                    push_counts[key] += value

        except GithubException as e:
            _undo_partial_issue(growing_tables,table_sizes)
            print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    WARNING: Skipping issue #{issue_number} due to GitHub error: {e}")
            continue

        except Exception as e:
            _undo_partial_issue(growing_tables,table_sizes)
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
                schema=schema,
                saved=saved
            )

    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Data extraction done! (Final percentage can differ from 100% since it's calculated based on the initial estimate of the number of issues.)")

    # cross-references made by items of this repository: link to the extracted item, or to an external_issue object
    for new_event,issue_object,source in pending_references.values():
        number = source.get('number') or _number_from_url(source.get('html_url'))
        source_object = issue_objects.get(number)
        if source_object is None:
            source_object = _get_object_external_issue(source,external_issues,object_types,objects,object_attributes,
                                                       object_attribute_values,existing_users,relation_qualifiers,
                                                       object_to_object,GITHUB_ACCESS_TOKEN)
        _link_cross_reference(new_event,issue_object,source_object,relation_qualifiers,event_to_object,object_to_object)

    # `referenced` events: the commit that made the reference; `pushed` events: the commit at the branch head.
    # Linked only when that commit is one of the extracted commits (of any item, hence after the loop).
    for new_event,sha,qualifier,description in pending_commit_links.values():
        commit_object = existing_commits.get(sha)
        if commit_object is not None:
            _get_or_create_qualifier(qualifier,relation_qualifiers)
            _link_event_to_object(new_event,commit_object,qualifier,description,relation_qualifiers,event_to_object)
    if push_records:
        print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    Push records: {push_counts['pushed']} pushed events; "
              f"{push_counts['force_push_matched']} force-pushes matched to the timeline's head_ref_force_pushed events.")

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
        schema=schema,
        saved=saved
    )
        
    print(f"{datetime.now().strftime("%d-%m-%Y %H:%M")}    All done!")


def _store_result(object_types:dict,object_attributes:dict,objects:dict,object_attribute_values:dict,
                  event_types:dict,event_attributes:dict,events:dict,event_attribute_values:dict,
                  relation_qualifiers:dict,event_to_object:dict,object_to_object:dict,event_to_object_attribute_value:dict,
                  repo_owner:str,repo_name:str,quack_db:str="./quack.duckdb",schema:str="main",saved:dict=None) -> None:
    """Stores all tables in `schema` of `quack_db`.
    `saved` (optional) holds, per table, the number of records stored by an earlier call during the same extraction.
    Between saves the tables only grow: records are added in insertion order and never changed afterwards, and an
    issue that fails is removed before the next save. A later save therefore appends the new records instead of
    rewriting every table; the first save (or a call without `saved`) writes all tables as before."""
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
    
    append = bool(saved) and all(len(tbl[1]) >= saved.get(tbl[0],len(tbl[1])+1) for tbl in tables_to_store)

    if not append:
        _clear_schema(quack_db,schema)

    # One connection for the whole save. Re-opening the file for every table can fail on Windows when another
    # process (for example a virus scanner) briefly holds the file that was just closed.
    with duckdb.connect(quack_db) as con:
        if append:
            con.begin() # all tables or none
        for tbl in tables_to_store:
            if append:
                _append_dataframe_to_duckdb(
                    df_records=_extract_dataframe(tbl[1],start=saved[tbl[0]]),
                    table_name=tbl[0],
                    schema_name=schema,
                    con=con
                    )
            else:
                _dataframe_to_persistent_duckdb(
                    df_records=_extract_dataframe(tbl[1]),
                    table_name=tbl[0],
                    duckdb_file_name=quack_db,
                    schema_name=schema,
                    con=con
                    )
            print(f"    Table {tbl[0]} ({len(tbl[1])} records) done.")
        if append:
            con.commit()

    if saved is not None:
        saved.update({tbl[0]:len(tbl[1]) for tbl in tables_to_store})


# Number of items whose timelines are fetched before the first of them is mapped. The accounts that appear in
# these items are then looked up in one request per 100 accounts instead of one request per account.
LOOKAHEAD = 100


def _issues_with_timelines(issues,lookahead:int=LOOKAHEAD,workers:int=0,github_access_token:str=None):
    """Yields `(issue, issue_data, timeline)` in listing order. The timelines of the next `lookahead` items are
    fetched first (one request at a time, in order, or by `workers` threads with a client each), and their
    accounts are registered for a batch lookup of their profiles (see `_get_user_data`). Mapping, and therefore
    every id, follows the same order as before."""

    def get_events_in_thread(issue_data):
        return _get_events(_issue_for_thread(issue_data,github_access_token))

    iterator = iter(issues)
    pool = ThreadPoolExecutor(workers,thread_name_prefix="pystackt-timeline") if workers and workers > 0 else None
    try:
        while True:
            batch = list(itertools.islice(iterator,lookahead))
            if not batch:
                return
            batch_data = [_get_issue_data(issue) for issue in batch]
            if pool is None:
                timelines = [_fetch_timeline(_get_events,issue) for issue in batch]
            else:
                timelines = list(pool.map(lambda issue_data: _fetch_timeline(get_events_in_thread,issue_data),batch_data))
            for issue_data,timeline in zip(batch_data,timelines):
                _register_accounts(issue_data,timeline)
            yield from zip(batch,batch_data,timelines)
    finally:
        if pool is not None:
            pool.shutdown(wait=True,cancel_futures=True)


def _undo_partial_issue(growing_tables:list,table_sizes:list) -> None:
    """Removes every record added after `table_sizes` were taken (dictionaries keep insertion order).
    Used when mapping an issue fails halfway, so that no issue is stored with a truncated timeline."""

    for table,size in zip(growing_tables,table_sizes):
        for key in list(table)[size:]:
            del table[key]

    return None
