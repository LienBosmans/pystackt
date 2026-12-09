from pystackt.extractors.github.class_definitions import *
from pystackt.extractors.github.get_data import _get_user_data, _parse_time
import json


def _nested(data:dict, *path):
    """Returns data[path[0]][path[1]]..., or None as soon as a level is missing."""
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


# Event attributes kept from timeline events in addition to `author_association`.
# Each value describes the event itself, at the time it happened. They are read from timeline events only:
# the issue payload used for the `created` event holds the *current* milestone and state reason of the issue,
# which would leak later information into the creation event.
EXTENDED_EVENT_ATTRIBUTES = {
    'label':        lambda d: _nested(d, 'label', 'name'),                               # labeled, unlabeled
    'review_state': lambda d: d.get('state') if d.get('event') == 'reviewed' else None,  # approved, changes_requested, commented (as submitted)
    'review_id':    lambda d: d.get('id') if d.get('event') == 'reviewed' else _nested(d, 'dismissed_review', 'review_id'),   # reviewed, review_dismissed: GitHub's id of the review
    'commit_id':    lambda d: d.get('commit_id'),                                        # closed, referenced, merged: the commit involved
    'state_reason': lambda d: d.get('state_reason'),                                     # closed, reopened: completed, not_planned, duplicate, reopened
    'milestone':    lambda d: _nested(d, 'milestone', 'title'),                          # milestoned, demilestoned
    'title_from':   lambda d: _nested(d, 'rename', 'from'),                              # renamed: the title before
    'title_to':     lambda d: _nested(d, 'rename', 'to'),                                # renamed: the title after
    # pushed (with `push_records`): one update of a pull request's branch, from the repository activity list
    'push_type':    lambda d: d.get('activity_type') if d.get('event') == 'pushed' else None,   # push, force_push, branch_creation, pr_merge, merge_queue_merge
    'branch':       lambda d: d.get('ref') if d.get('event') == 'pushed' else None,
    'before_sha':   lambda d: d.get('before') if d.get('event') == 'pushed' else None,
    'after_sha':    lambda d: d.get('after') if d.get('event') == 'pushed' else None,
    'inferred_from': lambda d: d.get('inferred_from'),                                   # closed: `closed_at` when GitHub has no event for the closing
    # commented, reviewed: the command lines (such as `/lgtm`) of the text as first written, one per line
    'commands':     lambda d: '\n'.join(d['commands']) if d.get('commands') else None,
    'via_app':      lambda d: _nested(d, 'performed_via_github_app', 'slug'),            # the GitHub App through which the event was made
    # from GraphQL (see get_data._details): a board's status before and after, whether a project's automation made a
    # board change, and a pull request's target branch before and after a change
    'status_from':  lambda d: _nested(d, 'details', 'status_from'),
    'status_to':    lambda d: _nested(d, 'details', 'status_to'),
    'automated':    lambda d: _boolean(_nested(d, 'details', 'automated')),
    'base_from':    lambda d: _nested(d, 'details', 'base_from'),
    'base_to':      lambda d: _nested(d, 'details', 'base_to'),
}


def _boolean(value):
    if value is None:
        return None
    return 'true' if value else 'false'

EVENT_ATTRIBUTE_DATATYPES = {'author_association': 'varchar', **{name: 'varchar' for name in EXTENDED_EVENT_ATTRIBUTES}}

def _item_type(issue_data:dict) -> str:
    '''The object type of an item of the repository: `pull_request` or `issue`. GitHub's REST API gives a pull request
    as an issue with a `pull_request` field. The two kinds have their own lifecycles, so object-centric tools see them
    apart.'''
    return 'pull_request' if issue_data.get('pull_request') else 'issue'


def _new_object_issue(issue_data:dict,object_types:dict,objects:dict,object_attributes:dict,object_attribute_values:dict) -> Object:
    '''Returns a new object of type `issue` or `pull_request` (see `_item_type`) and adds it to the objects dictionary.
    Next, calls function `new_issue_attributes` to create and store its attributes.'''

    description = f"#{issue_data.get('number')}"
    object_type = object_types.get(_item_type(issue_data))

    new_object = Object(object_type,description)
    objects[new_object.id] = new_object

    _new_issue_attributes(new_object,issue_data,object_attributes,object_attribute_values)

    return new_object


def _new_issue_attributes(issue_object:Object,issue_data:dict,object_attributes:dict,object_attribute_values:dict) -> None:
    '''Sets the attributes for a new object of type `issue` or `pull_request` and adds them to the object_attribute_values dictionary.'''

    item_type = issue_object.object_type_description
    attributes = [[f'{item_type}:number','number'],              # first string is key to get attribute, second string is key to use to extract from issue_data
                  [f'{item_type}:title','title'],
                  [f'{item_type}:timeline_url','timeline_url'],]
    
    timestamp = issue_data.get('created_at')
    
    for attribute_def in attributes:
        object_attribute = object_attributes.get(attribute_def[0])  # get object_attribute with attribute_name
        attribute_value = issue_data.get(attribute_def[1])          # extract attribute_value from issue_data with defined key

        new_object_attribute_value = ObjectAttributeValue(issue_object,object_attribute,timestamp,attribute_value)

        object_attribute_values[new_object_attribute_value.id] = new_object_attribute_value

    return None


def _get_object_user(user_data:dict,users:dict,object_types:dict,objects:dict,object_attributes:dict,object_attribute_values:dict,github_access_token:str,is_team:bool=False) -> Object:
    '''Returns a new or existing object of type 'User'. 
    In case new object is created, it is added to the objects and users dictionaries
    and `new_user_attributes` function is called to create and store its attributes.
    Teams are kept under `("team", id)`: a team and a user can have the same id.'''

    user_id = user_data.get("id")

    if user_id is None:
        committer_object = _get_object_committer(user_data,users,object_types,objects)
        return committer_object

    else:
        key = ("team",user_id) if is_team else user_id
        existing_user = users.get(key)

        if existing_user is not None:
            return existing_user
        
        else:
            if is_team:
                description = f"team:{user_id}"
            else:
                description = f"user:{user_id}"
            
            if is_team:
                object_type = object_types.get('team')
            else:
                object_type = object_types.get('user')

            new_object = Object(object_type,description)
            objects[new_object.id] = new_object
            users[key] = new_object

            if is_team:
                _new_team_attributes(new_object,user_data,object_attributes,object_attribute_values)
            else:
                _new_user_attributes(new_object,user_id,user_data,object_attributes,object_attribute_values,github_access_token)

            return new_object
        
def _new_user_attributes(user_object:Object,user_id,partial_user_data,object_attributes:dict,object_attribute_values:dict,github_access_token:str) -> None:
    '''Sets the attributes for a new object of type `user` and adds them to the object_attribute_values dictionary.'''

    attributes = [['user:id','id'],              # first string is key to get attribute, second string is key to use to extract from user_data
                  ['user:login','login'],
                  ['user:url','html_url'],
                  ['user:type','type'],]
    
    user_data = _get_user_data(user_id,github_access_token)
    if user_data is None:
        user_data = partial_user_data
        timestamp = '1970-01-01T00:00:00Z' # created_at timestamp cannot be fetched
    else:
        timestamp = user_data.get('created_at')
    
    for attribute_def in attributes:
        attribute_value = user_data.get(attribute_def[1])          # extract attribute_value from issue_data with defined key

        if attribute_value is not None:
            object_attribute = object_attributes.get(attribute_def[0])  # get object_attribute with attribute_name
            new_object_attribute_value = ObjectAttributeValue(user_object,object_attribute,timestamp,attribute_value)
            object_attribute_values[new_object_attribute_value.id] = new_object_attribute_value

    return None


def _new_team_attributes(team_object:Object,team_data:dict,object_attributes:dict,object_attribute_values:dict) -> None:
    '''Sets the attributes for a new object of type `team` and adds them to the object_attribute_values dictionary.'''

    attributes = [['team:id','id'],              # first string is key to get attribute, second string is key to use to extract from user_data
                  ['team:slug','slug'],
                  ['team:name','name'],
                  ['team:privacy','privacy'],
                  ['team:url','html_url'],]
    
    timestamp = '1970-01-01T00:00:00Z' # a lot of teams are private, therefore fetching the timestamp when the team is created is probably not possible anyway
    
    for attribute_def in attributes:
        attribute_value = team_data.get(attribute_def[1])          # extract attribute_value from issue_data with defined key

        if attribute_value is not None:
            object_attribute = object_attributes.get(attribute_def[0])  # get object_attribute with attribute_name
            new_object_attribute_value = ObjectAttributeValue(team_object,object_attribute,timestamp,attribute_value)
            object_attribute_values[new_object_attribute_value.id] = new_object_attribute_value

    return None


def _get_object_committer(user_data:dict,users:dict,object_types:dict,objects:dict) -> Object:
    '''Returns a new or existing object of type 'User', when only name and email are available.'''

    user_name = user_data.get("name")
    user_email = user_data.get("email")

    if user_email is None:
        print("Couldn't extract user email.")
        return None
    
    else:
        existing_user = users.get(user_email)

        if existing_user is not None:
            return existing_user
        
        else:
            description = f"committer:{user_name}"
            object_type = object_types.get('user')

            new_object = Object(object_type,description)

            objects[new_object.id] = new_object
            users[user_email] = new_object

            return new_object
        

def _new_object_commit(commit_event_data:dict,object_types:dict,objects:dict,object_attributes:dict,object_attribute_values:dict,existing_commits:dict) -> Object:
    '''Returns a new object of type `commit` and adds it to the objects dictionary.
    Next, calls function `new_commit_attributes` to create and store its attributes.
    A commit that was already seen (`existing_commits`: sha -> object), for example in another pull request, is
    returned instead of creating a second object for the same sha.'''

    sha = commit_event_data.get('sha')
    if sha is not None and sha in existing_commits:
        return existing_commits[sha]

    description = f"sha:{sha}"
    object_type = object_types.get('commit')

    new_object = Object(object_type,description)
    objects[new_object.id] = new_object
    if sha is not None:
        existing_commits[sha] = new_object

    _new_commit_attributes(new_object,commit_event_data,object_attributes,object_attribute_values)

    return new_object


def _new_commit_attributes(issue_object:Object,commit_event_data:dict,object_attributes:dict,object_attribute_values:dict) -> None:
    '''Sets the attributes for a new object of type `commit` and adds them to the object_attribute_values dictionary.'''
    
    attributes = [['commit:sha','sha'],              # first string is key to get attribute, second string is key to use to extract from issue_data
                  ['commit:commit_message','message'],
                  ['commit:url','html_url'],]
    
    timestamp = (commit_event_data.get('committer')).get('date')
    
    for attribute_def in attributes:
        object_attribute = object_attributes.get(attribute_def[0])  # get object_attribute with attribute_name
        attribute_value = commit_event_data.get(attribute_def[1])          # extract attribute_value from issue_data with defined key

        new_object_attribute_value = ObjectAttributeValue(issue_object,object_attribute,timestamp,attribute_value)

        object_attribute_values[new_object_attribute_value.id] = new_object_attribute_value

    return None


def _new_event_created(issue_data:dict,event_types:dict,events:dict,event_attributes:dict,event_attribute_values:dict) -> Event:
    '''Returns a new event of type `created` and adds it to the objects dictionary.
    Next, calls function `new_issue_attributes` to create and store its attributes. Of the extended attributes it gets
    only `commands` (from the description as first written) and `via_app`, which are known at the opening, since the
    issue payload holds the item's current values.'''

    description = f"create #{issue_data.get('number')}"
    timestamp = issue_data.get('created_at')
    event_type = _get_or_create_event_type('created',event_types)

    new_event = Event(event_type,timestamp,description)
    events[new_event.id] = new_event

    _new_event_attributes(new_event,issue_data,event_attributes,event_types,event_attribute_values)
    for name in ('commands','via_app'):
        _add_event_attribute(new_event,name,EXTENDED_EVENT_ATTRIBUTES[name](issue_data),event_types,event_attributes,event_attribute_values)

    return new_event


def _new_timeline_event(issue_object,timeline_event_data:dict,event_types:dict,events:dict,event_attributes:dict,event_attribute_values:dict,return_user_data:bool=False) -> Event:
    '''Returns new event. Event type is determined by `timeline_event_data`.
    New types are added to `event_types`. New event is added to `events`.
    Next, calls function `new_issue_attributes` to create and store its attributes (with `EXTENDED_EVENT_ATTRIBUTES`).
    In case `return_user_data` is set to `True`, the user data will be returned as a second argument.'''

    event_type_name = timeline_event_data.get('event')
    timestamp = timeline_event_data.get('created_at')
    user_data = {'actor':timeline_event_data.get('actor')}

    
    if event_type_name == 'committed':
        timestamp = (timeline_event_data.get('committer')).get('date')
        user_data = {'committer':timeline_event_data.get('committer')}

    elif event_type_name == 'reviewed':
        timestamp = timeline_event_data.get('submitted_at')
        user_data = {'actor':timeline_event_data.get('user')}

    elif event_type_name in ('review_requested','review_request_removed'):
        requested_reviewer = timeline_event_data.get('requested_reviewer')
        if requested_reviewer is not None:
            user_data['requested_reviewer'] = requested_reviewer
        
        requested_team = timeline_event_data.get('requested_team')
        if requested_team is not None:
            user_data['requested_team'] = requested_team

    elif event_type_name in ('assigned','unassigned'):
        user_data['assignee'] = timeline_event_data.get('assignee')

    if (event_type_name is None) or (timestamp is None) or (user_data is None): 
        # timeline_event_data does not follow the generic data mapping, or the exception handled above
        print(f"Couldn't map below event data for {event_type_name}")
        print(json.dumps(timeline_event_data))
        print('\n')
        if return_user_data: return [None,None] 
        else: return None
        
    # get the correct EventType object
    event_type = _get_or_create_event_type(event_type_name,event_types)

    # create new event and add it to events
    new_event = Event(event_type,timestamp,f"{event_type_name} ({issue_object.description})")
    events[new_event.id] = new_event

    _new_event_attributes(new_event,timeline_event_data,event_attributes,event_types,event_attribute_values,extended=True)

    if return_user_data:
        return [new_event,user_data]
    else:
        return new_event


def _new_event_attributes(new_event:Event,event_data:dict,event_attributes:dict,event_types:dict,event_attribute_values:dict,extended:bool=False) -> None:
    """Sets the attributes of a new event and add them to the event_attribute_values dictionary.
    With `extended=True` (timeline events, not the `created` event, whose payload holds the issue's current values),
    the attributes in `EXTENDED_EVENT_ATTRIBUTES` are added when the event carries a value.
    An extended attribute is defined for an event type only once a value occurs for that type."""

    attributes = [['author_association','author_association'],]     # first string is key to get attribute, second string is key to use to extract from event_data

    for attribute_def in attributes:
        # get event_attribute with attribute_name
        event_attribute = _get_or_create_event_attribute(attribute_def[0],new_event.event_type_description,event_types,event_attributes)

        # extract attribute_value from issue_data with defined key
        attribute_value = event_data.get(attribute_def[1])

        if attribute_value is not None:
            new_event_attribute_value = EventAttributeValue(new_event,event_attribute,attribute_value)
            event_attribute_values[new_event_attribute_value.id] = new_event_attribute_value

    if extended:
        for attribute_name,get_value in EXTENDED_EVENT_ATTRIBUTES.items():
            attribute_value = get_value(event_data)
            if attribute_value is None:
                continue
            event_attribute = _get_or_create_event_attribute(attribute_name,new_event.event_type_description,event_types,event_attributes)
            new_event_attribute_value = EventAttributeValue(new_event,event_attribute,str(attribute_value))
            event_attribute_values[new_event_attribute_value.id] = new_event_attribute_value

    return None


def _get_or_create_event_type(description:str,event_types:dict) -> EventType:
    """Use `description` as key to retrieve item from `event_types`.
     If item does not exist, create new EventType object and add it to `event_types`."""
    event_type = event_types.get(description)

    if event_type is None:
        event_type = EventType(description)
        event_types[description] = event_type

    return event_type


def _get_or_create_event_attribute(attribute_description:str,event_type_description:str,event_types:dict,event_attributes:dict) -> EventAttribute:
    """Use `attribute_description` and `event_type.description` as key to retrieve item from `event_attributes`.
     If item does not exist, create new EventAttribute object and add it to `event_attributes`."""
    
    key = f"{event_type_description}:{attribute_description}"
    event_attribute = event_attributes.get(key)

    if event_attribute is None:
        event_type = _get_or_create_event_type(event_type_description,event_types)

        if attribute_description in EVENT_ATTRIBUTE_DATATYPES:
            datatype = EVENT_ATTRIBUTE_DATATYPES[attribute_description]
        else: # catch-all just in case
            print(f"Unknown attribute_description '{attribute_description}' detected, defaulted to 'string' as datatype. Please add this attribute in the function `get_or_create_event_attribute()` for next time.")
            datatype = 'varchar'

        event_attribute = EventAttribute(event_type,attribute_description,datatype)
        event_attributes[key] = event_attribute

    return event_attribute


def _link_event_to_object(event:Event,object:Object,qualifier_name,description,relation_qualifiers:dict,event_to_object:dict) -> EventToObjectRelation:
    '''Returns a new event-to-object link and adds it to the event_to_object dictionary.'''
    
    new_link = EventToObjectRelation(event,object,relation_qualifiers.get(qualifier_name),description)
    event_to_object[new_link.id] = new_link

    return  new_link

def _link_object_to_object(from_object:Object,to_object:Object,timestamp,qualifier_name,description,relation_qualifiers:dict,object_to_object:dict) -> ObjectToObjectRelation:
    '''Returns a new object-to-object link and adds it to the object_to_object dictionary.'''
    
    new_link = ObjectToObjectRelation(from_object,to_object,relation_qualifiers.get(qualifier_name),timestamp,description)
    object_to_object[new_link.id] = new_link

    return  new_link


# ---------- cross-references ---------------------------------------------------------------------------------------
# The issue or pull request that mentions an extracted issue is in the payload of the `cross-referenced` event
# (`source.issue`). If it is part of the extraction, the event is linked to its `issue` or `pull_request` object. Otherwise (another
# repository, or this repository but not extracted) it becomes a lightweight object of type `external_issue`, with the
# fields that come with the reference. Object types, attributes and qualifiers are created on first use.

EXTERNAL_ISSUE_ATTRIBUTES = [  # attribute, datatype, value from the `source.issue` payload
    ('repository', 'varchar', lambda s: _source_repository(s)),
    ('number', 'integer', lambda s: s.get('number') or _number_from_url(s.get('html_url'))),
    ('kind', 'varchar', lambda s: 'pull_request' if (s.get('pull_request') or '/pull/' in (s.get('html_url') or '')) else 'issue'),
    ('url', 'varchar', lambda s: s.get('html_url')),
    ('title', 'varchar', lambda s: s.get('title')),
    ('state', 'varchar', lambda s: s.get('state')),
    ('opened_at', 'timestamp', lambda s: s.get('created_at')),
    ('closed_at', 'timestamp', lambda s: s.get('closed_at')),
    ('merged_at', 'timestamp', lambda s: _nested(s, 'pull_request', 'merged_at')),
]


def _source_repository(source:dict):
    """`owner/name` of a referencing issue or pull request, from its payload or its URL."""
    full_name = _nested(source, 'repository', 'full_name')
    if full_name:
        return full_name
    parts = (source.get('html_url') or '').split('/')
    return f"{parts[3]}/{parts[4]}" if len(parts) > 4 else None


def _number_from_url(url):
    try:
        return int((url or '').rstrip('/').split('/')[-1])
    except ValueError:
        return None


def _get_or_create_qualifier(name:str,relation_qualifiers:dict):
    qualifier = relation_qualifiers.get(name)
    if qualifier is None:
        qualifier = RelationQualifier(name,'varchar')
        relation_qualifiers[name] = qualifier
    return qualifier


def _get_object_external_issue(source:dict,external_issues:dict,object_types:dict,objects:dict,object_attributes:dict,
                               object_attribute_values:dict,users:dict,relation_qualifiers:dict,object_to_object:dict,github_access_token:str) -> Object:
    """Returns the `external_issue` object for a referencing issue or pull request outside the extraction (one per URL).
    Its attributes come from the reference payload, and `title`, `state`, `closed_at` and `merged_at` are values at
    extraction."""

    url = source.get('html_url')
    existing = external_issues.get(url)
    if existing is not None:
        return existing

    object_type = object_types.get('external_issue')
    if object_type is None:
        object_type = ObjectType('external_issue')
        object_types['external_issue'] = object_type
    new_object = Object(object_type,f"external:{_source_repository(source)}#{source.get('number') or _number_from_url(url)}")
    objects[new_object.id] = new_object
    external_issues[url] = new_object

    timestamp = source.get('created_at') or '1970-01-01T00:00:00Z'
    for name,datatype,get_value in EXTERNAL_ISSUE_ATTRIBUTES:
        value = get_value(source)
        if value is None:
            continue
        key = f"external_issue:{name}"
        attribute = object_attributes.get(key)
        if attribute is None:
            attribute = ObjectAttribute(object_type,name,datatype)
            object_attributes[key] = attribute
        value_row = ObjectAttributeValue(new_object,attribute,timestamp,value)
        object_attribute_values[value_row.id] = value_row

    author = source.get('user')
    if isinstance(author,dict) and author.get('id') is not None:
        author_object = _get_object_user(author,users,object_types,objects,object_attributes,object_attribute_values,github_access_token)
        if author_object is not None:
            _link_object_to_object(new_object,author_object,timestamp,'created',"created by",
                                   {'created':_get_or_create_qualifier('created',relation_qualifiers)},object_to_object)

    return new_object


def _link_cross_reference(event:Event,issue_object:Object,source_object:Object,relation_qualifiers:dict,
                          event_to_object:dict,object_to_object:dict) -> None:
    """Links a `cross-referenced` event to the item that made the reference (qualifier `source`), and the referenced
    issue to that item (object-to-object qualifier `referenced_by`, at the time of the reference)."""

    qualifiers = {name:_get_or_create_qualifier(name,relation_qualifiers) for name in ('source','referenced_by')}
    _link_event_to_object(event,source_object,'source',"referencing issue or pull request",qualifiers,event_to_object)
    _link_object_to_object(issue_object,source_object,event.timestamp,'referenced_by',"referenced by",qualifiers,object_to_object)

    return None


def _apply_title_history(issue_object:Object,renames:list,object_attributes:dict,object_attribute_values:dict) -> None:
    """Gives an issue its dated title history. The issue payload holds the title at extraction, which would otherwise
    be stamped as the title at opening. `renames` are `(timestamp, from, to)` of its `renamed` events in timeline order:
    the title at opening becomes the first rename's `from`, and every rename adds a value at its time. Renames without
    both titles (a payload that lacks them) leave the issue as it was."""

    renames = [rename for rename in renames if rename[1] is not None and rename[2] is not None]
    if not renames:
        return None
    title_attribute = object_attributes.get(f'{issue_object.object_type_description}:title')
    for value in reversed(object_attribute_values.values()):   # the issue's own values are among the newest
        if value.object_id == issue_object.id and value.object_attribute_id == title_attribute.id:
            value.attribute_value = renames[0][1]
            break
    for timestamp,_,title in renames:
        new_value = ObjectAttributeValue(issue_object,title_attribute,timestamp,title)
        object_attribute_values[new_value.id] = new_value

    return None


# updates of a branch: a creation pushes its first commits, and `pr_merge` and `merge_queue_merge` on a pull request's own
# branch are another pull request merged into it (stacked pull requests)
PUSH_RECORD_TYPES = ('branch_creation','push','force_push','pr_merge','merge_queue_merge')


def _assign_pushes(pull_heads:dict,activity:list,repository:str) -> dict:
    """Pull request number -> the records of its head branch in the repository activity list, in time order.

    Covered are pull requests from a branch of `repository` itself (pushes to forks are not in its record) that were
    opened on or after the first record (GitHub keeps the record only from some date on, so an older pull request would
    get only part of its history). A pull request gets the updates of its branch from the branch's creation, or from
    the closing of an earlier pull request from the same branch if that is later, or else from its own opening. Those
    made while it was closed are left out by `_while_open`, from its timeline (GitHub closes a pull request whose branch
    is deleted, so a deletion needs no rule of its own). Pull requests open at the same time from the same branch share
    its updates."""

    if not activity:
        return {}
    records = sorted((r for r in activity if r.get('timestamp')),key=lambda r: (_parse_time(r['timestamp']),r.get('id') or 0))
    coverage_start = _parse_time(records[0]['timestamp'])
    by_ref = {}
    for record in records:
        by_ref.setdefault(record.get('ref'),[]).append((_parse_time(record['timestamp']),record))
    pulls_by_ref = {}   # every pull request from a branch of the repository: their closings bound later windows
    for number,head in pull_heads.items():
        if (head.get('head_repo') or '').lower() == repository.lower() and head.get('head_ref') and head.get('created_at'):
            pulls_by_ref.setdefault(f"refs/heads/{head['head_ref']}",[]).append(number)

    pushes = {}
    for ref,numbers in pulls_by_ref.items():
        branch = by_ref.get(ref,[])
        times = {n:(_parse_time(pull_heads[n]['created_at']),
                    _parse_time(pull_heads[n]['closed_at']) if pull_heads[n].get('closed_at') else None) for n in numbers}
        for number in numbers:
            opened = times[number][0]
            if opened < coverage_start:
                continue
            created = max((t for t,r in branch if r.get('activity_type') == 'branch_creation' and t <= opened),default=None)
            earlier_close = max((c for n,(o,c) in times.items() if n != number and o < opened and c is not None and c <= opened),default=None)
            if created is not None and (earlier_close is None or created > earlier_close):
                after,inclusive = created,True       # the branch was (re)created for this pull request: from its first push
            elif earlier_close is not None:
                after,inclusive = earlier_close,False
            else:
                after,inclusive = opened,True        # the branch's creation is not in the record
            pushes[number] = [r for t,r in branch if r.get('activity_type') in PUSH_RECORD_TYPES
                              and (t >= after if inclusive else t > after)]
    return pushes


def _while_open(records:list,state_changes:list) -> list:
    """The branch updates of a pull request (from `_assign_pushes`) that were made while it was open: before its first
    closing, or after a reopening and up to the next closing. `state_changes` are `(time, 'closed'|'reopened')` from its
    timeline. An update at the time of a closing counts as made while open."""

    closings = sorted(state_changes)
    def is_open(t):
        last = None
        for when,change in closings:
            if when >= t:
                break
            last = change
        return last != 'closed'
    return [r for r in records if is_open(_parse_time(r['timestamp']))]


def _add_event_attribute(event:Event,name:str,value,event_types:dict,event_attributes:dict,event_attribute_values:dict) -> None:
    if value is not None:
        attribute = _get_or_create_event_attribute(name,event.event_type_description,event_types,event_attributes)
        attribute_value = EventAttributeValue(event,attribute,value)
        event_attribute_values[attribute_value.id] = attribute_value


FORCE_PUSH_MATCH_SECONDS = 120


def _map_pushes(issue_object:Object,records:list,forced_events:list,pending_commit_links:dict,existing_users:dict,
                event_types:dict,events:dict,event_attributes:dict,event_attribute_values:dict,object_types:dict,objects:dict,
                object_attributes:dict,object_attribute_values:dict,relation_qualifiers:dict,event_to_object:dict,
                github_access_token:str) -> dict:
    """Adds a pull request's branch updates from the repository activity list. A force-push that the timeline
    already has as `head_ref_force_pushed` (within FORCE_PUSH_MATCH_SECONDS) only gains the branch heads before and
    after, so that no update appears twice. Every other record becomes a `pushed` event at GitHub's time of the
    update, linked to the pull request and the account that pushed. Its link (qualifier `head`) to the commit at the
    branch's head after the update is added to `pending_commit_links`, made after all items are mapped when that commit
    is one of the extracted commits. Returns counts."""

    qualifiers = {name:_get_or_create_qualifier(name,relation_qualifiers) for name in ('timeline_event','actor')}
    unmatched = list(forced_events)
    counts = {'pushed':0,'force_push_matched':0}
    for record in records:
        if record.get('activity_type') == 'force_push' and unmatched:
            when = _parse_time(record['timestamp'])
            nearest = min(unmatched,key=lambda e: abs((_parse_time(e.timestamp) - when).total_seconds()))
            if abs((_parse_time(nearest.timestamp) - when).total_seconds()) <= FORCE_PUSH_MATCH_SECONDS:
                unmatched.remove(nearest)
                _add_event_attribute(nearest,'before_sha',record.get('before'),event_types,event_attributes,event_attribute_values)
                _add_event_attribute(nearest,'after_sha',record.get('after'),event_types,event_attributes,event_attribute_values)
                counts['force_push_matched'] += 1
                continue
        payload = {'event':'pushed','created_at':record.get('timestamp'),'actor':record.get('actor'),'ref':record.get('ref'),
                   'before':record.get('before'),'after':record.get('after'),'activity_type':record.get('activity_type')}
        event = _new_timeline_event(issue_object,payload,event_types,events,event_attributes,event_attribute_values)
        if event is None:
            continue
        _link_event_to_object(event,issue_object,'timeline_event','pushed',qualifiers,event_to_object)
        if record.get('actor'):
            actor = _get_object_user(record['actor'],existing_users,object_types,objects,object_attributes,object_attribute_values,github_access_token)
            if actor is not None:
                _link_event_to_object(event,actor,'actor','actor',qualifiers,event_to_object)
        if record.get('after'):
            pending_commit_links[event.id] = (event,record['after'],'head',"branch head after the update")
        counts['pushed'] += 1
    return counts


# ---------- what GraphQL adds: projects, issue types, links between items, branches, diffs and releases -----------------

def _get_object_named(type_name:str,key:str,attributes:list,timestamp,named:dict,object_types:dict,objects:dict,
                      object_attributes:dict,object_attribute_values:dict) -> Object:
    '''Returns the object of type `type_name` with `key`, one per key (`named`: (type, key) -> object), made on first use
    with `attributes` ([(name, datatype, value)]) at `timestamp`. The type and its attributes are made on first use too.'''

    existing = named.get((type_name,key))
    if existing is not None:
        return existing
    object_type = object_types.get(type_name)
    if object_type is None:
        object_type = object_types[type_name] = ObjectType(type_name)
    new_object = Object(object_type,f"{type_name}:{key}")
    objects[new_object.id] = new_object
    named[(type_name,key)] = new_object
    for name,datatype,value in attributes:
        _add_object_attribute(new_object,object_type,name,datatype,timestamp,value,object_attributes,object_attribute_values)
    return new_object


def _add_object_attribute(an_object:Object,object_type:ObjectType,name:str,datatype:str,timestamp,value,
                          object_attributes:dict,object_attribute_values:dict) -> None:
    '''Adds a value of attribute `name` to an object at `timestamp`, unless the value is None. The attribute is defined
    on first use.'''
    if value is None:
        return
    attribute = object_attributes.get(f"{object_type.description}:{name}")
    if attribute is None:
        attribute = object_attributes[f"{object_type.description}:{name}"] = ObjectAttribute(object_type,name,datatype)
    row = ObjectAttributeValue(an_object,attribute,timestamp,value)
    object_attribute_values[row.id] = row


def _link_named(event:Event,an_object:Object,qualifier:str,description:str,relation_qualifiers:dict,event_to_object:dict) -> None:
    _get_or_create_qualifier(qualifier,relation_qualifiers)
    _link_event_to_object(event,an_object,qualifier,description,relation_qualifiers,event_to_object)


def _map_details(event:Event,raw:dict,pending_targets:dict,named:dict,object_types:dict,objects:dict,object_attributes:dict,
                 object_attribute_values:dict,relation_qualifiers:dict,event_to_object:dict) -> None:
    '''Links an event to what its details (see get_data._details) refer to: the project of a board event (a `project`
    object, key its address, with its number and title at extraction, qualifier `project`), the issue types of an issue
    type event (an `issue_type` object, key its name at extraction, qualifiers `issue_type` and, for a change,
    `previous_issue_type`), and the items of a link between items, a closing (`closer`, `duplicate_of`) or a duplicate
    mark. Items may be mapped later, so they are linked after all items are mapped (`pending_targets`).'''

    details = raw.get('details') or {}
    tables = (named,object_types,objects,object_attributes,object_attribute_values)
    project = details.get('project')
    if project and project.get('url'):
        project_object = _get_object_named('project',project['url'],[('number','integer',project.get('number')),
                                           ('title','varchar',project.get('title')),('url','varchar',project['url'])],event.timestamp,*tables)
        _link_named(event,project_object,'project',"GitHub project",relation_qualifiers,event_to_object)
    for key,qualifier in (('issue_type','issue_type'),('issue_type_from','previous_issue_type')):
        if details.get(key):
            type_object = _get_object_named('issue_type',details[key],[('name','varchar',details[key])],event.timestamp,*tables)
            _link_named(event,type_object,qualifier,qualifier.replace('_',' '),relation_qualifiers,event_to_object)
    for key,qualifier in (('target',details.get('qualifier')),('closer','closer'),('duplicate_of','duplicate_of')):
        if details.get(key) and qualifier:
            pending_targets[(event.id,qualifier)] = (event,details[key],qualifier)


def _link_target(event:Event,target:dict,qualifier:str,repository:str,issue_objects:dict,external_issues:dict,object_types:dict,
                 objects:dict,object_attributes:dict,object_attribute_values:dict,users:dict,relation_qualifiers:dict,
                 event_to_object:dict,object_to_object:dict,github_access_token:str) -> None:
    '''Links an event to the item its details refer to (`target`, in the shape of a cross-reference's source): the
    extracted item, or else an `external_issue` object.'''
    target_object = issue_objects.get(target.get('number')) if (_source_repository(target) or '').lower() == repository.lower() else None
    if target_object is None:
        target_object = _get_object_external_issue(target,external_issues,object_types,objects,object_attributes,object_attribute_values,
                                                   users,relation_qualifiers,object_to_object,github_access_token)
    _link_named(event,target_object,qualifier,qualifier.replace('_',' '),relation_qualifiers,event_to_object)


def _new_pull_request_attributes(issue_object:Object,issue_data:dict,head:dict,base_changes:list,named:dict,object_types:dict,
                                 objects:dict,object_attributes:dict,object_attribute_values:dict,relation_qualifiers:dict,
                                 object_to_object:dict) -> None:
    '''Adds to a pull request object, at its opening: its head branch (`head_branch`), whether the head is in a fork
    (`from_fork`), its target branch (`base_branch`) and its diff at extraction (`additions`, `deletions`,
    `changed_files`, and a `file` object per changed file, key its path, linked from the pull request with qualifier
    `changed`), and the target branch after each change (`base_changes`: (time, before, after) of its
    `base_ref_changed` and `automatic_base_change_succeeded` events). The branch names are values at extraction, since
    GitHub renames them in its pull requests when a branch is renamed. The target branch at opening is the earlier
    branch of the first change, or else the one at extraction.'''

    opened = issue_data.get('created_at')
    pull_type = object_types[issue_object.object_type_description]
    changes = [change for change in base_changes if change[1] and change[2]]
    diff = issue_data.get('diff') or {}
    values = [('head_branch','varchar',opened,head.get('head_ref')),('from_fork','varchar',opened,_boolean(head.get('from_fork'))),
              ('base_branch','varchar',opened,changes[0][1] if changes else head.get('base_ref')),
              *(('base_branch','varchar',when,after) for when,_,after in changes),
              *((name,'integer',opened,diff.get(name)) for name in ('additions','deletions','changed_files'))]
    for name,datatype,timestamp,value in values:
        _add_object_attribute(issue_object,pull_type,name,datatype,timestamp,value,object_attributes,object_attribute_values)
    if diff.get('files'):
        _get_or_create_qualifier('changed',relation_qualifiers)
    for path in diff.get('files') or []:
        file_object = _get_object_named('file',path,[('path','varchar',path)],opened,named,object_types,objects,object_attributes,object_attribute_values)
        _link_object_to_object(issue_object,file_object,opened,'changed',"file changed by the pull request",relation_qualifiers,object_to_object)


def _time_at_first_use(named:dict,events:dict,event_to_object:dict,object_to_object:dict,object_attribute_values:dict,
                       relation_qualifiers:dict) -> None:
    """Times every object of `named` (projects, issue types, releases, files) at its first use: the earliest event that
    links it, or for a file the earliest opening among the pull requests that changed it. Such an object is made when
    the first item that uses it is mapped, and items are mapped newest first."""

    ids = {an_object.id for an_object in named.values()}
    first = {}
    for link in event_to_object.values():
        if link.object_id in ids:
            when = events[link.event_id].timestamp
            first[link.object_id] = min(first.get(link.object_id,when),when)
    changed = relation_qualifiers.get('changed')
    for relation in object_to_object.values():
        if changed is not None and relation.qualifier_id == changed.id and relation.target_object_id in ids:
            first[relation.target_object_id] = min(first.get(relation.target_object_id,relation.timestamp),relation.timestamp)
    for row in object_attribute_values.values():
        if row.object_id in first:
            row.timestamp = first[row.object_id]


def _map_releases(releases:list,merges:dict,named:dict,event_types:dict,events:dict,event_attributes:dict,event_attribute_values:dict,
                  object_types:dict,objects:dict,object_attributes:dict,object_attribute_values:dict,relation_qualifiers:dict,
                  event_to_object:dict) -> dict:
    '''Adds events for every merged pull request whose merge commit is in a release published at or after the merge (see
    get_data._get_releases): `released` at the publication of the first such full release that contains it, and
    `prereleased` at the publication of the first such release that contains it when that is a prerelease (published
    before that full release), each linked to the pull request and to a `release` object (key its tag, with its tag,
    address and whether it is a prerelease, qualifier `release`). `merges`: pull request id -> (pull request object,
    merge commit SHA, time of the merge). Two pull requests can have the same merge commit, when the commits of one were
    already in the base, and each gets its events. A release published before the merge that lists it (its tag moved
    later) is passed over and counted in `published_before_the_merge`. Returns counts.'''

    listing = {}   # sha -> the releases that list it, oldest first
    for release in releases:
        for sha in release['commits'] or []:
            listing.setdefault(sha,[]).append(release)
    _get_or_create_qualifier('release',relation_qualifiers)
    counts = {'released':0,'prereleased':0,'published_before_the_merge':0}
    for pull_object,sha,merged_at in merges.values():
        after_merge = [release for release in listing.get(sha,[]) if _parse_time(release['published_at']) >= _parse_time(merged_at)]
        counts['published_before_the_merge'] += len(after_merge) < len(listing.get(sha,[]))
        earliest = after_merge[0] if after_merge else None
        first_full = next((release for release in after_merge if not release['prerelease']),None)
        for event_type,release in (('prereleased',earliest if earliest and earliest['prerelease'] else None),('released',first_full)):
            if release is None:
                continue
            event = _new_timeline_event(pull_object,{'event':event_type,'created_at':release['published_at']},event_types,events,event_attributes,event_attribute_values)
            release_object = _get_object_named('release',release['tag_name'],[('tag','varchar',release['tag_name']),('url','varchar',release.get('html_url')),
                                                                              ('prerelease','varchar',_boolean(release['prerelease']))],
                                               release['published_at'],named,object_types,objects,object_attributes,object_attribute_values)
            _link_event_to_object(event,pull_object,'timeline_event',event_type,relation_qualifiers,event_to_object)
            _link_event_to_object(event,release_object,'release',"first release of its kind that contains the merge",relation_qualifiers,event_to_object)
            counts[event_type] += 1
    return counts
