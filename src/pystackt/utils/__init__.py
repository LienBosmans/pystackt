import duckdb
from contextlib import contextmanager


@contextmanager
def _connection(quack_db:str,con=None):
    """Yields `con` if given (an open connection that the caller closes), otherwise a new connection to `quack_db`
    that is closed afterwards. Steps that share one connection avoid re-reading the catalogue and writing a
    checkpoint for every step."""
    if con is not None:
        yield con
    else:
        with duckdb.connect(quack_db) as quack:
            yield quack


def _clear_schema(quack_db:str,schema_name:str,con=None):
    """Creates a schema `schema_name`, drops and overwrites existing schema if exists."""
    if schema_name == "main":
        print('Cannot drop schema "main" because it is an internal system entry')
    else:
        print(f"Overwriting schema '{schema_name}'")

        sql_str = (
            f"CREATE SCHEMA IF NOT EXISTS {schema_name};"
            f"DROP SCHEMA {schema_name} CASCADE;"
            f"CREATE SCHEMA {schema_name};"
        )

        with _connection(quack_db,con) as quack:
            quack.sql(sql_str)

    return None


def _create_view(quack_db:str,schema_name:str,view_name:str,select_statement:str,con=None):
    """Creates a view `view_name` in the schema `schema_name` of DuckDB database file `quack_db`,
    using the SQL code in `select_statement`."""

    sql_str = '''--sql
        create or replace view  ''' + f"{schema_name}.{view_name}" + ''' as       
            ''' + select_statement + '\n'

    with _connection(quack_db,con) as quack:
        quack.sql(sql_str)

    return None


def _create_table(quack_db:str,schema_name:str,table_name:str,select_statement:str):
    """Creates a table `table_name` in the schema `schema_name` of DuckDB database file `quack_db`,
    using the SQL code in `select_statement`."""

    sql_str = '''--sql
        create or replace table  ''' + f"{schema_name}.{table_name}" + ''' as       
            ''' + select_statement + '\n'

    with duckdb.connect(quack_db) as quack:
        quack.sql(sql_str)

    return None
