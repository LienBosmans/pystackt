from pystackt.extractors.github.class_definitions import *
from itertools import islice
import polars as pl
import duckdb

def _extract_dataframe(table:dict,start:int=0) -> pl.DataFrame:
    """Converts a dictionary of objects into a table (as a dataframe). With `start`, only the records after the
    first `start` records (in insertion order) are converted, and polars infers the column types from all of them
    instead of the first 100: such a batch is appended to an existing table, whose column types are fixed."""

    lst_records = []
    for record in islice(table.values(),start,None):
        lst_records.append(record.get_dict())

    if start:
        return pl.DataFrame(lst_records,infer_schema_length=None)

    df_records = pl.DataFrame(lst_records)

    return df_records

def _dataframe_to_persistent_duckdb(df_records:pl.DataFrame,table_name:str,duckdb_file_name,schema_name:str,con=None) -> None:
    """Stores a dataframe in a duckdb table (in defined duckdb_file database).
    Overwrites a table if it already exists. Uses the open connection `con` if given."""

    # connect to DuckDB database
    if con is None:
        con = duckdb.connect(duckdb_file_name)

    # drop table if it already exists
    con.sql('''--sql
    drop table if exists ''' + f"{schema_name}.{table_name}" + '''
    ''')

    # check if empty table needs to be generated
    if not df_records.is_empty():
        select_statement = _get_sql_statement(table_name,is_empty_table=False)
    else:
        select_statement = _get_sql_statement(table_name,is_empty_table=True)
    
    # write table to database
    con.sql('''--sql
    create table  ''' + f"{schema_name}.{table_name}" + ''' as       
        ''' + select_statement + '\n'
    )

    return None

def _append_dataframe_to_duckdb(df_records:pl.DataFrame,table_name:str,schema_name:str,con) -> None:
    """Appends a dataframe to an existing duckdb table (created by `_dataframe_to_persistent_duckdb`),
    with the same casts."""

    if df_records.is_empty():
        return None

    select_statement = _get_sql_statement(table_name,is_empty_table=False)
    con.sql(f"insert into {schema_name}.{table_name} " + select_statement)

    return None

def _get_sql_statement(table_name:str,is_empty_table:bool,df_name:str="df_records"):
    """Used to generate an empty table in case the dataframe is empty,
    or to cast all columns to the correct datatype."""

    if table_name == 'event_types':
        columns = [['id',  'INTEGER'],  ['description','VARCHAR']]
    elif table_name == 'events':
        columns = [['id','INTEGER'],  ['event_type_id', 'INTEGER'], ['timestamp','TIMESTAMP'], ['description','VARCHAR']]
    elif table_name == 'event_attributes':
        columns = [['id','INTEGER'],  ['event_type_id', 'INTEGER'], ['description','VARCHAR'], ['datatype','VARCHAR']]
    elif table_name == 'event_attribute_values':
        columns = [['id','INTEGER'],  ['event_id','INTEGER'], ['event_attribute_id','INTEGER'],['attribute_value','VARCHAR']]
    elif table_name == 'object_types':
        columns = [['id','INTEGER'],  ['description','VARCHAR']]
    elif table_name == 'objects':
        columns = [['id','INTEGER'],  ['object_type_id','INTEGER'], ['description','VARCHAR']]
    elif table_name == 'object_attributes':
        columns = [['id','INTEGER'],  ['object_type_id','INTEGER'], ['description','VARCHAR'], ['datatype','VARCHAR']]
    elif table_name == 'object_attribute_values':
        columns = [['id','INTEGER'],  ['object_id','INTEGER'], ['object_attribute_id','INTEGER'], ['timestamp','TIMESTAMP'], ['attribute_value','VARCHAR']]
    elif table_name == 'event_to_object':
        columns = [['id','INTEGER'],  ['event_id','INTEGER'], ['object_id','INTEGER'], ['qualifier_id','INTEGER'], ['qualifier_value','VARCHAR']]
    elif table_name == 'event_to_object_attribute_value':
        columns = [['id','INTEGER'],  ['event_id','INTEGER'], ['object_attribute_value_id','INTEGER'], ['qualifier_id','INTEGER'], ['qualifier_value','VARCHAR']]
    elif table_name == 'object_to_object':
        columns = [['id','INTEGER'],  ['source_object_id','INTEGER'], ['target_object_id','INTEGER'], ['qualifier_id','INTEGER'], ['timestamp','TIMESTAMP'], ['qualifier_value','VARCHAR']]
    elif table_name == 'relation_qualifiers':
        columns = [['id','INTEGER'],  ['description','VARCHAR'], ['datatype','VARCHAR']]
    
    if is_empty_table:
        select_statement = "select " + ",".join([f"null::{column[1]} as {column[0]}" for column in columns]) + " where 1!=1"
    else:
       select_statement = "select " + ",".join([f"{column[0]}::{column[1]} as {column[0]}" for column in columns]) + f" from {df_name}"

    return select_statement
