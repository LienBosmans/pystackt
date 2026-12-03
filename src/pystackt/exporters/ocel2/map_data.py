import duckdb

from pystackt.utils import _connection


def _ocel2_type_map(column:str) -> str:
    """SQL expression that turns an event or object type name into a name that is safe for a table name
    (`event_<type_map>`, `object_<type_map>`). The type name itself (`ocel_type`) is kept as in the source."""
    return f"lower(replace(replace({column},' ','_'),'-','_'))"


def _create_ocel2_table(table_name:str,table_columns:list[str],sql_query:str,quack_db:str="./quack.duckdb",schema_out:str="ocel2",con=None):
    """Creates `table_name` in `schema_out` of the DuckDB database `quack_db` 
    with columns defined in `table_columns` using the `sql_query` to generate the data."""

    print(f"    creating OCEL 2.0 table '{table_name}'")

    sql_str = (
        f"CREATE OR REPLACE TABLE {schema_out}.{table_name} ({", ".join(table_columns)});"
        f"INSERT INTO {schema_out}.{table_name} {sql_query};"
    )

    with _connection(quack_db,con) as quack:
        quack.sql(sql_str)

    return None


def _ocel2_event(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            events.id as ocel_id,
            event_types.description as ocel_type
        from
            """ + f"{schema_in}.events" + """--sql
            left join """ + f"{schema_in}.event_types" + """--sql
                on events.event_type_id = event_types.id
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("event",['ocel_id VARCHAR','ocel_type VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_event_map_type(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event_map_type` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            description as ocel_type,
            """ + _ocel2_type_map("description") + """ as ocel_type_map
        from
            """ + schema_in + ".event_types"

    # Write OCEL 2.0 table
    _create_ocel2_table("event_map_type",['ocel_type VARCHAR','ocel_type_map VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_event_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `event_object` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`."""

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
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("event_object",['ocel_event_id VARCHAR','ocel_object_id VARCHAR','ocel_qualifier VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object_object` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`. Only first object-to-object connections are used because 
    OCEL 2.0 does not support dynamic object-to-object relationships."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        with first_object_to_object as (
            select
                source_object_id,
                target_object_id,
                qualifier_id
            from
                """ + f"{schema_in}.object_to_object as object_to_object" + """--sql
            group by
                source_object_id,
                target_object_id,
                qualifier_id
        )

        select
            first_object_to_object.source_object_id as ocel_source_id,
            first_object_to_object.target_object_id as ocel_target_id,
            qualifiers.description as ocel_qualifier
        from
            first_object_to_object
            inner join """ + f"{schema_in}.relation_qualifiers as qualifiers" + """--sql
                on first_object_to_object.qualifier_id = qualifiers.id
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("object_object",['ocel_source_id VARCHAR','ocel_target_id VARCHAR','ocel_qualifier VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            objects.id as ocel_id,
            object_types.description as ocel_type
        from
            """ + f"{schema_in}.objects" + """--sql
            left join """ + f"{schema_in}.object_types" + """--sql
                on objects.object_type_id = object_types.id
    """

    # Write OCEL 2.0 table
    _create_ocel2_table("object",['ocel_id VARCHAR','ocel_type VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _ocel2_object_map_type(quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Creates the OCEL 2.0 `object_map_type` table in `schema_out` using the tables in `schema_in` 
    of the DuckDB database `quack_db`."""

    # Prepare OCEL 2.0 table
    sql_query = """--sql
        select
            description as ocel_type,
            """ + _ocel2_type_map("description") + """ as ocel_type_map
        from
            """ + f"{schema_in}.object_types"

    # Write OCEL 2.0 table
    _create_ocel2_table("object_map_type",['ocel_type VARCHAR','ocel_type_map VARCHAR'],sql_query,quack_db,schema_out,con=con)

    return None


def _get_map_types(quack_db:str="./quack.duckdb",schema_out:str="ocel2",is_event:bool=True,con=None):
    """Returns a list of all OCEL 2.0 event map types (if `is_event = True`) or object map types (if `is_event = False`)."""
    if is_event:
        sql_str = f"SELECT ocel_type_map FROM {schema_out}.event_map_type"
    else:
        sql_str = f"SELECT ocel_type_map FROM {schema_out}.object_map_type"

    with _connection(quack_db,con) as quack:
        map_types = [row[0] for row in quack.sql(sql_str).fetchall()]

    return map_types


def _get_event_type_unpivoted(schema_in:str="main") -> str:
    """Returns a SQL string that fetches all the event type data, in unpivotted format."""

    sql_str = """--sql
        with unpivoted_table as (
            select
                events.id as ocel_id,
                events.timestamp as ocel_time,
                event_attributes.description as attribute_column_name,
                event_attribute_values.attribute_value as attribute_value,
                event_attributes.datatype as attribute_datatype,
                lower(replace(replace(event_types.description,' ','_'),'-','_')) as ocel_type_map
            from
                """ + f"{schema_in}.events as events" + """--sql
                left join """ + f"{schema_in}.event_attribute_values as event_attribute_values" + """--sql
                    on events.id = event_attribute_values.event_id
                left join """ + f"{schema_in}.event_attributes as event_attributes" + """--sql
                    on event_attributes.id = event_attribute_values.event_attribute_id
                inner join """ + f"{schema_in}.event_types as event_types" + """--sql
                    on events.event_type_id = event_types.id
        )

        select * from unpivoted_table    
    """

    return sql_str


def _get_object_type_unpivoted(schema_in:str="main") -> str:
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
                lower(replace(replace(object_types.description,' ','_'),'-','_')) as ocel_type_map
            from
                 """ + f"{schema_in}.objects as objects" + """--sql
                left join  """ + f"{schema_in}.object_attribute_values as object_attribute_values" + """--sql
                    on objects.id = object_attribute_values.object_id
                left join  """ + f"{schema_in}.object_attributes as object_attributes" + """--sql
                    on object_attributes.id = object_attribute_values.object_attribute_id
                inner join  """ + f"{schema_in}.object_types as object_types" + """--sql
                    on objects.object_type_id = object_types.id
        )

        select * from unpivoted_table  
    """

    return sql_str


def _get_attributes(ocel_type:str,is_event:bool,quack_db:str="./quack.duckdb",schema_in:str="main",schema_out:str="ocel2",con=None):
    """Returns list of attribute columns."""

    if is_event:
        sql_get_unpivoted_data = _get_event_type_unpivoted(schema_in)
    else:
        sql_get_unpivoted_data = _get_object_type_unpivoted(schema_in)

    sql_str = """--sql
        select distinct 
            attribute_column_name,
            attribute_datatype
        from 
           unpivoted_data
        where 
            """ + f"ocel_type_map = '{ocel_type}'" + """--sql
            and attribute_column_name is not null 
            and attribute_datatype is not null
        order by
            attribute_column_name   -- a fixed column order: `distinct` alone returns rows in any order
    """

    with _connection(quack_db,con) as quack:
        unpivoted_data = quack.sql(sql_get_unpivoted_data)
        attribute_columns = [list(row) for row in quack.sql(sql_str).fetchall()]

    return attribute_columns


def _get_attributes_all_types(is_event:bool,quack_db:str="./quack.duckdb",schema_in:str="main",con=None) -> dict:
    """Returns {ocel_type_map: list of [attribute column, datatype]} for all event types (`is_event = True`) or
    object types, in one pass over the unpivoted data instead of one pass per type. Columns are in alphabetical order,
    as in `_get_attributes`; `_ocel2_type_tables` uses this only for types with at most one attribute column."""

    if is_event:
        sql_get_unpivoted_data = _get_event_type_unpivoted(schema_in)
    else:
        sql_get_unpivoted_data = _get_object_type_unpivoted(schema_in)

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

    # Attribute columns of all types in one pass. A type with two or more attribute columns asks `_get_attributes`
    # again, so that the column order is the one of the per-type query, as before.
    attributes_all_types = _get_attributes_all_types(is_event,quack_db,schema_in,con=con)

    def attributes_of(ocel_type):
        attribute_columns = attributes_all_types.get(ocel_type,[])
        if len(attribute_columns) > 1:
            attribute_columns = _get_attributes(ocel_type,is_event,quack_db,schema_in,schema_out,con=con)
        return attribute_columns

    for ocel_type in map_types:
        if not is_event:
            # objects need an initial row each, plus change rows; see `_ocel2_object_type_table`
            attribute_columns = attributes_of(ocel_type)
            _ocel2_object_type_table(ocel_type,attribute_columns,quack_db,schema_in,schema_out,con=con)
            continue

        table_prefix = "event_"
        sql_get_unpivoted_data = _get_event_type_unpivoted(schema_in)
        table_columns = ['ocel_id VARCHAR','ocel_time TIMESTAMP']

        table_name = table_prefix + ocel_type
        attribute_columns = attributes_of(ocel_type)

        cast_columns_str = ""
        for column_name,datatype in attribute_columns:
            table_columns.append(column_name + ' ' + datatype.upper())
            cast_columns_str = f"{cast_columns_str}\n       {column_name}::{datatype} as {column_name},"

        cast_columns_str = cast_columns_str[:-1] # remove last comma

        # Prepare OCEL 2.0 table
        sql_query = """--sql
            with unpivoted_table as (
                select 
                    * 
                from 
                    """ + f"({sql_get_unpivoted_data})" + """--sql
                where 
                    """ + f"ocel_type_map = '{ocel_type}'" + """--sql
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
    attribute values; later rows record changes, with `ocel_changed_field` naming the changed attribute.
    The initial row holds the earliest value of every attribute and is timed at the earliest attribute timestamp
    of the object (1970-01-01 when no timestamp is known). A change row is written for every later value
    that differs from the previous value of the same attribute. Objects without attributes still get an
    initial row, so that every object exists for tools that build objects from these rows (for example PM4Py)."""

    initial_columns = ""
    change_columns = ""
    for column_name,datatype in attribute_columns:
        initial_columns += f",\n                max(case when attribute_name = '{column_name}' and value_rank = 1 then attribute_value end)::{datatype} as {column_name}"
        change_columns += f",\n                (case when attribute_name = '{column_name}' then attribute_value end)::{datatype} as {column_name}"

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
                left join """ + f"{schema_in}.object_attribute_values as object_attribute_values" + """--sql
                    on objects.id = object_attribute_values.object_id
                left join """ + f"{schema_in}.object_attributes as object_attributes" + """--sql
                    on object_attributes.id = object_attribute_values.object_attribute_id
            where
                """ + _ocel2_type_map("object_types.description") + f" = '{ocel_type}'" + """--sql
        ),
        ranked_values as (
            select
                *,
                row_number() over (partition by ocel_id, attribute_name order by value_time, value_id) as value_rank,
                lag(attribute_value) over (partition by ocel_id, attribute_name order by value_time, value_id) as previous_value
            from
                object_values
        ),
        initial_rows as (
            select
                ocel_id,
                coalesce(min(case when attribute_name is not null then value_time end), make_date(1970,1,1)::datetime) as ocel_time,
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
                value_rank > 1
                and attribute_value is distinct from previous_value
        )

        select * from initial_rows
        union all
        select * from change_rows
    """

    table_columns = ['ocel_id VARCHAR','ocel_time TIMESTAMP','ocel_changed_field VARCHAR']
    table_columns += [column_name + ' ' + datatype.upper() for column_name,datatype in attribute_columns]

    _create_ocel2_table("object_" + ocel_type,table_columns,sql_query,quack_db,schema_out,con=con)

    return None
