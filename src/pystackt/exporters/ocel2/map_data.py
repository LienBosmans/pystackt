from pystackt.utils import _connection


# `event_<map>` and `object_<map>` must not name a table of the format itself (`event_object`, `event_map_type`,
# `object_object`, `object_map_type`)
RESERVED_MAPS = ('map_type','object')


def _type_maps(descriptions:list) -> dict:
    """Type name -> its `ocel_type_map`, which names its table (`event_<map>`, `object_<map>`): the name in lower case,
    with spaces and hyphens replaced by underscores. A name that would give the table of an earlier name in
    `descriptions`, or one of the format's own tables, gets `_2` appended (or `_3`, and so on)."""

    maps,used = {},set(RESERVED_MAPS)
    for description in descriptions:
        base = description.lower().replace(' ','_').replace('-','_')
        name,number = base,1
        while name in used:
            number += 1
            name = f"{base}_{number}"
        used.add(name)
        maps[description] = name
    return maps


def _quoted(name:str) -> str:
    """`name` as an SQL identifier, so that a table or attribute name may hold spaces and other characters."""
    return '"' + name.replace('"','""') + '"'


def _literal(text:str) -> str:
    """`text` as an SQL string."""
    return "'" + text.replace("'","''") + "'"


def _check_ids(quack_db:str="./quack.duckdb",schema_in:str="main",con=None):
    """Raises a ValueError if a table of `schema_in` has a row without an id or two rows with the same id, which the
    keys of OCEL 2.0 do not allow (and which would make an event or object ambiguous)."""

    with _connection(quack_db,con) as quack:
        for table in ('events','objects','event_types','object_types','event_attributes','object_attributes','relation_qualifiers'):
            rows,ids = quack.sql(f"select count(*), count(distinct id) from {schema_in}.{table}").fetchone()
            if rows != ids:
                raise ValueError(f"{schema_in}.{table} has {rows - ids} rows without an id or with the id of another row: "
                                 "the OCEL 2.0 export needs one id per row.")

    return None


def _create_ocel2_table(table_name:str,table_columns:list[str],sql_query:str,quack_db:str="./quack.duckdb",schema_out:str="ocel2",con=None):
    """Creates `table_name` in `schema_out` of the DuckDB database `quack_db`
    with columns defined in `table_columns` using the `sql_query` to generate the data."""

    print(f"    creating OCEL 2.0 table '{table_name}'")

    sql_str = (
        f"CREATE OR REPLACE TABLE {schema_out}.{_quoted(table_name)} ({", ".join(table_columns)});"
        f"INSERT INTO {schema_out}.{_quoted(table_name)} {sql_query};"
    )

    with _connection(quack_db,con) as quack:
        quack.sql(sql_str)

    return None


def _ocel2_map_type(is_event:bool,quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event_map_type` table (if `is_event = True`) or `object_map_type` table in `schema_out`:
    every type name of `schema_in` once, with its `ocel_type_map` (see `_type_maps`), in the order of the types' ids."""

    kind = 'event' if is_event else 'object'
    print(f"    creating OCEL 2.0 table '{kind}_map_type'")
    with _connection(quack_db,con) as quack:
        descriptions = [description for description, in quack.sql(
            f"select description from {schema_in}.{kind}_types where description is not null "
            "group by description order by min(id), description").fetchall()]
        quack.sql(f"CREATE OR REPLACE TABLE {schema_out}.{kind}_map_type (ocel_type VARCHAR, ocel_type_map VARCHAR)")
        if descriptions:
            quack.executemany(f"INSERT INTO {schema_out}.{kind}_map_type VALUES (?, ?)",list(_type_maps(descriptions).items()))

    return None


def _ocel2_event(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event` table in `schema_out` using the tables in `schema_in`
    of the DuckDB database `quack_db`. An event without a time or a type is left out (see `_report_left_out`)."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            events.id as ocel_id,
            event_types.description as ocel_type
        from
            """ + f"{schema_in}.events" + """--sql
            inner join """ + f"{schema_in}.event_types" + """--sql
                on events.event_type_id = event_types.id
        where
            events.timestamp is not null
            and event_types.description is not null
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("event",['ocel_id VARCHAR','ocel_type VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_event_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event_object` table in `schema_out` using the tables in `schema_in`
    of the DuckDB database `quack_db`. A relation to an event or object that the `event` or `object` table lacks, or
    without a qualifier, is left out (see `_report_left_out`)."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select distinct -- OCEL 2.0 allows each (event, object, qualifier) triple once
            event_to_object.event_id as ocel_event_id,
            event_to_object.object_id as ocel_object_id,
            qualifiers.description as ocel_qualifier
        from
            """ + f"{schema_in}.event_to_object as event_to_object" + """--sql
            inner join """ + f"{schema_in}.relation_qualifiers as qualifiers" + """--sql
                on event_to_object.qualifier_id = qualifiers.id
        where
            qualifiers.description is not null
            and cast(event_to_object.event_id as varchar) in (select ocel_id from """ + f"{schema_out}.event" + """)
            and cast(event_to_object.object_id as varchar) in (select ocel_id from """ + f"{schema_out}.object" + """)
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("event_object",['ocel_event_id VARCHAR','ocel_object_id VARCHAR','ocel_qualifier VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object_object` table in `schema_out` using the tables in `schema_in`
    of the DuckDB database `quack_db`. OCEL 2.0 has no time on object-to-object relations, so each source, target and
    qualifier that was ever related gives one row, also when the relation was removed later. A relation to an object
    that the `object` table lacks, or without a qualifier, is left out (see `_report_left_out`)."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select distinct
            object_to_object.source_object_id as ocel_source_id,
            object_to_object.target_object_id as ocel_target_id,
            qualifiers.description as ocel_qualifier
        from
            """ + f"{schema_in}.object_to_object as object_to_object" + """--sql
            inner join """ + f"{schema_in}.relation_qualifiers as qualifiers" + """--sql
                on object_to_object.qualifier_id = qualifiers.id
        where
            qualifiers.description is not null
            and cast(object_to_object.source_object_id as varchar) in (select ocel_id from """ + f"{schema_out}.object" + """)
            and cast(object_to_object.target_object_id as varchar) in (select ocel_id from """ + f"{schema_out}.object" + """)
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("object_object",['ocel_source_id VARCHAR','ocel_target_id VARCHAR','ocel_qualifier VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object` table in `schema_out` using the tables in `schema_in`
    of the DuckDB database `quack_db`. An object without a type is left out (see `_report_left_out`)."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            objects.id as ocel_id,
            object_types.description as ocel_type
        from
            """ + f"{schema_in}.objects" + """--sql
            inner join """ + f"{schema_in}.object_types" + """--sql
                on objects.object_type_id = object_types.id
        where
            object_types.description is not null
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("object",['ocel_id VARCHAR','ocel_type VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _report_left_out(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Prints how many events, objects and relations of `schema_in` the OCEL 2.0 tables in `schema_out` leave out, if any:
    events without a time or a type, objects without a type, and relations without a qualifier or to an event or object
    that is missing or left out. A relation counts once per (source, target, qualifier), as OCEL 2.0 keeps it."""

    counts = {
        'events without a time or a type': (f"select count(*) from {schema_in}.events",f"select count(*) from {schema_out}.event"),
        'objects without a type': (f"select count(*) from {schema_in}.objects",f"select count(*) from {schema_out}.object"),
        'event-to-object relations without a qualifier, or to an event or object that is missing or left out': (
            f"""select count(*) from (select distinct links.event_id, links.object_id, qualifiers.description
                from {schema_in}.event_to_object as links left join {schema_in}.relation_qualifiers as qualifiers
                on links.qualifier_id = qualifiers.id)""",
            f"select count(*) from {schema_out}.event_object"),
        'object-to-object relations without a qualifier, or to an object that is missing or left out': (
            f"""select count(*) from (select distinct links.source_object_id, links.target_object_id, qualifiers.description
                from {schema_in}.object_to_object as links left join {schema_in}.relation_qualifiers as qualifiers
                on links.qualifier_id = qualifiers.id)""",
            f"select count(*) from {schema_out}.object_object"),
    }
    with _connection(quack_db,con) as quack:
        left_out = {what:quack.sql(source).fetchone()[0] - quack.sql(exported).fetchone()[0]
                    for what,(source,exported) in counts.items()}
    left_out = [f"{what}: {number}" for what,number in left_out.items() if number]
    if left_out:
        print(f"WARNING: the OCEL 2.0 export leaves out {'. '.join(left_out)}.")

    return left_out


def _get_map_types(quack_db:str="./quack.duckdb",schema_out:str="ocel2",is_event:bool=True,con=None):
    """Returns a list of all OCEL 2.0 event map types (if `is_event = True`) or object map types (if `is_event = False`)."""
    if is_event:
        sql_str = f"SELECT ocel_type_map FROM {schema_out}.event_map_type"
    else:
        sql_str = f"SELECT ocel_type_map FROM {schema_out}.object_map_type"

    with _connection(quack_db,con) as quack:
        map_types = [row[0] for row in quack.sql(sql_str).fetchall()]

    return map_types


def _get_event_type_unpivoted(schema_in:str="main",schema_out:str="ocel2") -> str:
    """Returns a SQL string that fetches all the event type data of the events in the `event` table, in unpivotted
    format."""

    sql_str = """--sql
        with unpivoted_table as (
            select
                events.id as ocel_id,
                events.timestamp as ocel_time,
                event_attributes.description as attribute_column_name,
                event_attribute_values.attribute_value as attribute_value,
                event_attributes.datatype as attribute_datatype,
                maps.ocel_type_map as ocel_type_map
            from
                """ + f"{schema_in}.events as events" + """--sql
                left join """ + f"{schema_in}.event_attribute_values as event_attribute_values" + """--sql
                    on events.id = event_attribute_values.event_id
                left join """ + f"{schema_in}.event_attributes as event_attributes" + """--sql
                    on event_attributes.id = event_attribute_values.event_attribute_id
                inner join """ + f"{schema_in}.event_types as event_types" + """--sql
                    on events.event_type_id = event_types.id
                inner join """ + f"{schema_out}.event_map_type as maps" + """--sql
                    on maps.ocel_type = event_types.description
            where
                events.timestamp is not null
        )

        select * from unpivoted_table
    """

    return sql_str


def _get_object_type_unpivoted(schema_in:str="main",schema_out:str="ocel2") -> str:
    """Returns a SQL string that fetches all the object type data, in unpivotted format."""

    sql_str = """--sql
        with unpivoted_table as (
            select
                objects.id as ocel_id,
                case
                    when object_attribute_values.timestamp is null then make_date(1970,1,1)::datetime -- default NULL date in ocel2
                    else object_attribute_values.timestamp
                end as ocel_time,
                object_attributes.description as attribute_column_name,
                object_attributes.description as ocel_changed_field,
                object_attribute_values.attribute_value as attribute_value,
                object_attributes.datatype as attribute_datatype,
                maps.ocel_type_map as ocel_type_map
            from
                 """ + f"{schema_in}.objects as objects" + """--sql
                left join  """ + f"{schema_in}.object_attribute_values as object_attribute_values" + """--sql
                    on objects.id = object_attribute_values.object_id
                left join  """ + f"{schema_in}.object_attributes as object_attributes" + """--sql
                    on object_attributes.id = object_attribute_values.object_attribute_id
                inner join  """ + f"{schema_in}.object_types as object_types" + """--sql
                    on objects.object_type_id = object_types.id
                inner join """ + f"{schema_out}.object_map_type as maps" + """--sql
                    on maps.ocel_type = object_types.description
        )

        select * from unpivoted_table
    """

    return sql_str


def _get_attributes_all_types(is_event:bool,quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None) -> dict:
    """Returns {ocel_type_map: list of [attribute column, datatype]} for all event types (`is_event = True`) or
    object types, in one pass over the unpivoted data instead of one pass per type. Columns are in alphabetical order."""

    if is_event:
        sql_get_unpivoted_data = _get_event_type_unpivoted(schema_in,schema_out)
    else:
        sql_get_unpivoted_data = _get_object_type_unpivoted(schema_in,schema_out)

    sql_str = """--sql
        select distinct
            ocel_type_map,
            attribute_column_name,
            attribute_datatype
        from
            """ + f"({sql_get_unpivoted_data})" + """--sql
        where
            attribute_column_name is not null
            and attribute_datatype is not null
        order by
            ocel_type_map,
            attribute_column_name
    """

    attributes = {}
    with _connection(quack_db,con) as quack:
        for ocel_type,column_name,datatype in quack.sql(sql_str).fetchall():
            attributes.setdefault(ocel_type,[]).append([column_name,datatype])

    return attributes


def _ocel2_type_tables(is_event:bool,quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event_<type>` tables (if `is_event = True`) or `object_<type>` tables (if `is_event = False`)
    in `schema_out` using the tables in `schema_in` of the DuckDB database `quack_db`."""

    map_types = _get_map_types(quack_db,schema_out,is_event,con=con)

    attributes_all_types = _get_attributes_all_types(is_event,quack_db,schema_in,schema_out,con=con)
    attributes_of = lambda ocel_type: attributes_all_types.get(ocel_type,[])

    for ocel_type in map_types:
        if not is_event:
            # objects need an initial row each, plus change rows (see `_ocel2_object_type_table`)
            attribute_columns = attributes_of(ocel_type)
            _ocel2_object_type_table(ocel_type,attribute_columns,quack_db,schema_in,schema_out,con=con)
            continue

        table_prefix = "event_"
        sql_get_unpivoted_data = _get_event_type_unpivoted(schema_in,schema_out)
        table_columns = ['ocel_id VARCHAR','ocel_time TIMESTAMP']

        table_name = table_prefix + ocel_type
        attribute_columns = attributes_of(ocel_type)

        cast_columns_str = ""
        for column_name,datatype in attribute_columns:
            table_columns.append(_quoted(column_name) + ' ' + datatype.upper())
            cast_columns_str = f"{cast_columns_str}\n       {_quoted(column_name)}::{datatype} as {_quoted(column_name)},"

        cast_columns_str = cast_columns_str[:-1] # remove last comma

        # Prepare OCEL 2.0 table
        sql_query = """--sql
            with unpivoted_table as (
                select
                    *
                from
                    """ + f"({sql_get_unpivoted_data})" + """--sql
                where
                    """ + f"ocel_type_map = {_literal(ocel_type)}" + """--sql
            ),
            pivoted_table as (
                PIVOT unpivoted_table
                on attribute_column_name
                using first(attribute_value)
                group by
                    """ + ("ocel_id, ocel_time," if is_event else "ocel_id, ocel_time, ocel_changed_field,") + """--sql
            ),
            cast_attribute_columns as (
                select
                    """ + ("ocel_id, ocel_time," if is_event else "ocel_id, ocel_time, ocel_changed_field,") + """--sql
                    """ + cast_columns_str + """--sql
                from
                    pivoted_table
            )

            select * from cast_attribute_columns
        """

        # Write OCEL 2.0 table
        _create_ocel2_table(table_name,table_columns,sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object_type_table(ocel_type:str,attribute_columns:list,quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object_<type>` table for one object type.

    OCEL 2.0 expects one *initial* row per object, with `ocel_changed_field` NULL, that holds the initial
    attribute values. Later rows record changes, with `ocel_changed_field` naming the changed attribute.
    The initial row is timed at the earliest attribute timestamp of the object (1970-01-01 when no timestamp is known)
    and holds the first value of every attribute set at that time. An attribute first set later gets a change row at
    that time, and a change row is written for every later value that differs from the previous value of the same
    attribute, so that no value is shown before it was set. Objects without attributes still get an
    initial row, so that every object exists for tools that build objects from these rows (for example PM4Py)."""

    initial_columns = ""
    change_columns = ""
    for column_name,datatype in attribute_columns:
        initial_columns += (f",\n                max(case when attribute_name = {_literal(column_name)} and value_rank = 1 "
                            f"and value_time = object_time then attribute_value end)::{datatype} as {_quoted(column_name)}")
        change_columns += f",\n                (case when attribute_name = {_literal(column_name)} then attribute_value end)::{datatype} as {_quoted(column_name)}"

    sql_query = """--sql
        with object_values as (
            select
                objects.id as ocel_id,
                coalesce(object_attribute_values.timestamp, make_date(1970,1,1)::datetime) as value_time,
                object_attribute_values.id as value_id,
                object_attributes.description as attribute_name,
                object_attribute_values.attribute_value as attribute_value
            from
                """ + f"{schema_in}.objects as objects" + """--sql
                inner join """ + f"{schema_in}.object_types as object_types" + """--sql
                    on objects.object_type_id = object_types.id
                inner join """ + f"{schema_out}.object_map_type as maps" + """--sql
                    on maps.ocel_type = object_types.description
                left join """ + f"{schema_in}.object_attribute_values as object_attribute_values" + """--sql
                    on objects.id = object_attribute_values.object_id
                left join """ + f"{schema_in}.object_attributes as object_attributes" + """--sql
                    on object_attributes.id = object_attribute_values.object_attribute_id
            where
                """ + f"maps.ocel_type_map = {_literal(ocel_type)}" + """--sql
        ),
        ranked_values as (
            select
                *,
                row_number() over (partition by ocel_id, attribute_name order by value_time, value_id) as value_rank,
                lag(attribute_value) over (partition by ocel_id, attribute_name order by value_time, value_id) as previous_value,
                coalesce(min(case when attribute_name is not null then value_time end) over (partition by ocel_id),
                         make_date(1970,1,1)::datetime) as object_time
            from
                object_values
        ),
        initial_rows as (
            select
                ocel_id,
                min(object_time) as ocel_time,
                null::varchar as ocel_changed_field""" + initial_columns + """
            from
                ranked_values
            group by
                ocel_id
        ),
        change_rows as (
            select
                ocel_id,
                value_time as ocel_time,
                attribute_name as ocel_changed_field""" + change_columns + """
            from
                ranked_values
            where
                attribute_name is not null
                and (value_rank > 1 or value_time > object_time)
                and attribute_value is distinct from previous_value
        )

        select * from initial_rows
        union all
        select * from change_rows
    """

    table_columns = ['ocel_id VARCHAR','ocel_time TIMESTAMP','ocel_changed_field VARCHAR']
    table_columns += [_quoted(column_name) + ' ' + datatype.upper() for column_name,datatype in attribute_columns]

    _create_ocel2_table("object_" + ocel_type,table_columns,sql_query,quack_db,schema_out,con=con)

    return None
