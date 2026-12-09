import os
import sqlite3
from contextlib import closing, suppress
import duckdb

from pystackt.utils import _connection
from pystackt.exporters.ocel2.map_data import _quoted


def _sqlite_column_definitions(table_name:str,columns:list) -> str:
    """Returns the column definitions of an OCEL 2.0 table in SQLite, with the keys the OCEL 2.0 relational format
    declares: primary keys on events, objects and type maps, and foreign keys from every table to the event,
    object and type-map tables. `columns` is a list of (name, datatype) as stored in DuckDB."""

    datatype = {name:dtype for name,dtype in columns}
    names = [name for name,_ in columns]
    plain = lambda name: f'{_quoted(name)} {datatype[name]}'

    if table_name in ('event_map_type','object_map_type'):
        return "ocel_type TEXT PRIMARY KEY, ocel_type_map TEXT NOT NULL UNIQUE"
    if table_name in ('event','object'):
        return f"ocel_id TEXT PRIMARY KEY, ocel_type TEXT NOT NULL REFERENCES {table_name}_map_type(ocel_type)"
    if table_name == 'event_object':
        return ("ocel_event_id TEXT NOT NULL REFERENCES event(ocel_id), "
                "ocel_object_id TEXT NOT NULL REFERENCES object(ocel_id), "
                "ocel_qualifier TEXT NOT NULL, PRIMARY KEY (ocel_event_id, ocel_object_id, ocel_qualifier)")
    if table_name == 'object_object':
        return ("ocel_source_id TEXT NOT NULL REFERENCES object(ocel_id), "
                "ocel_target_id TEXT NOT NULL REFERENCES object(ocel_id), "
                "ocel_qualifier TEXT NOT NULL, PRIMARY KEY (ocel_source_id, ocel_target_id, ocel_qualifier)")

    definitions = []
    for name in names:
        if name == 'ocel_id' and table_name.startswith('event_'):
            definitions.append("ocel_id TEXT PRIMARY KEY REFERENCES event(ocel_id)")
        elif name == 'ocel_id':
            definitions.append("ocel_id TEXT NOT NULL REFERENCES object(ocel_id)")
        elif name == 'ocel_time':
            definitions.append("ocel_time TIMESTAMP NOT NULL")
        elif name == 'ocel_changed_field':
            definitions.append("ocel_changed_field TEXT")
        else:
            definitions.append(plain(name))
    return ", ".join(definitions)


def _copy_schema_to_sqlite(quack_db:str="./quack.duckdb",quack_schema:str="ocel2",sqlite_db:str="./ocel2.sqlite",con=None):
    """Copies the tables inside `quack_schema` of DuckDB database `quack_db` into a (new) SQLite database `sqlite_db`.
    Tables are created with the primary and foreign keys of the OCEL 2.0 relational format, which tools such as
    PM4Py validate. Tables in `sqlite_db` will be overwritten if they already exist, but other tables
    will not be deleted. It is therefore recommended to always create a new SQLite database file. If writing fails,
    a new file is removed again, and an existing one loses the tables written to it (see `_remove_export`)."""

    get_columns_sql = (f"SELECT table_name, column_name, data_type FROM information_schema.columns "
                       f"WHERE table_schema = '{quack_schema}' ORDER BY table_name, ordinal_position")

    with _connection(quack_db,con) as quack:
        columns = {}
        for table_name,column_name,data_type in quack.sql(get_columns_sql).fetchall():
            columns.setdefault(table_name,[]).append((column_name,data_type))

    existed,declared = os.path.exists(sqlite_db),False
    try:
        # 1. Declare the tables, with keys, in SQLite (one transaction instead of one per statement)
        with closing(sqlite3.connect(sqlite_db)) as lite, lite:
            lite.execute("BEGIN")
            for table_name,table_columns in columns.items():
                lite.execute(f'DROP TABLE IF EXISTS {_quoted(table_name)}')
                lite.execute(f'CREATE TABLE {_quoted(table_name)} ({_sqlite_column_definitions(table_name,table_columns)})')
        declared = True

        # 2. Fill them from DuckDB (one transaction instead of one per table)
        with _connection(quack_db,con) as quack:
            quack.sql(f"ATTACH '{sqlite_db.replace("'","''")}' as sqlite_db (TYPE sqlite);")
            try:
                quack.begin()
                try:
                    for table_name,table_columns in columns.items():
                        column_list = ", ".join(_quoted(name) for name,_ in table_columns)
                        quack.sql(f'INSERT INTO sqlite_db.{_quoted(table_name)} ({column_list}) SELECT {column_list} FROM {quack_schema}.{_quoted(table_name)};')
                    quack.commit()
                except BaseException:
                    with suppress(duckdb.Error):   # a failed commit has ended the transaction already
                        quack.rollback()
                    raise
            finally:
                quack.sql("DETACH sqlite_db;")
    except BaseException:
        if declared or not existed:   # a failed declaration is rolled back and leaves an existing file as it was
            _remove_export(sqlite_db,existed,list(columns))
        raise

    # 3. Check that every reference resolves
    with closing(sqlite3.connect(sqlite_db)) as lite:
        broken = lite.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        print(f"WARNING: {len(broken)} rows in {sqlite_db} reference a missing event, object or type, for example {broken[0]}.")

    return None


def _remove_export(sqlite_db:str,existed:bool,tables:list) -> None:
    """After a failed export: removes `sqlite_db` if the export created it, else drops `tables` from it, so that no
    half-written log is left. Prints a warning if that fails too."""

    try:
        if not existed:
            if os.path.exists(sqlite_db):
                os.remove(sqlite_db)
            return
        with closing(sqlite3.connect(sqlite_db)) as lite, lite:
            for table_name in tables:
                lite.execute(f'DROP TABLE IF EXISTS {_quoted(table_name)}')
    except (OSError,sqlite3.Error) as e:
        print(f"WARNING: the export to {sqlite_db} failed, and its tables could not be removed again ({e}).")
