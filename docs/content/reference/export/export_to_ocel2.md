# PyStack't Data Exporters Overview

## 📤 Export to OCEL 2.0

### 📝 Example
```python
from pystackt import *

export_to_ocel2(
    quack_db="./stackt.duckdb",
    schema_in="main",
    schema_out="ocel2",
    sqlite_db="./ocel2_stackt.sqlite"
)
```

| Parameter     | Type   | Description                                                  |
|---------------|--------|--------------------------------------------------------------|
| `quack_db`    | `str`  | Path to the DuckDB database file containing the input data.  |
| `schema_in`   | `str`  | Name of the schema in the DuckDB file that contains the input data. Needs to be stored using in Stack't relational schema. |
| `schema_out`  | `str`  | Name of the schema where the OCEL 2.0 tables will be created first. If schema already exists, it will be cleared first. |
| `sqlite_db`   | `str`  | Path to the SQLite file used to export the OCEL 2.0 tables. A new file is created if it doesn't exist yet *(recommended)*. Existing tables will be overwritten but will **not** be deleted first. |


#### Input data (`quack_db`,`schema_in`)
The input data for this function needs to be stored in a DuckDB database file using the Stack't relational schema. The path to the DuckDB file is defined in `quack_db`. The schema in which the data is stored is defined by `schema_in`.

#### Output data (`schema_out`,`sqlite_db`)
The output data in OCEL 2.0 format will be first written to the schema `schema_out` in `quack_db`. If this schema already exists, all existing tables in the schema will be deleted first.

Afterwards all tables in `schema_out` will be copied to a SQLite database file defined by `sqlite_db`. If the file does not exist yet, a new file will be created (**recommended**). Otherwise, existing tables will be overwritten. However, existing tables will not be deleted first, so if the new output uses different object/event types you should always create a new SQLite file!

#### What the SQLite file contains
- **Keys.** Tables are declared with the keys of the OCEL 2.0 relational format: primary keys on `event`, `object` and the type-map tables, and foreign keys from every other table to them. Event-to-object and object-to-object relations are unique per (source, target, qualifier).
- **Objects.** Every object has one initial row in its `object_<type>` table (`ocel_changed_field` is NULL), timed at the earliest timestamp of its attribute values (1970-01-01 when none is known), with the first value of each attribute set at that time. An attribute first set later gets a change row at that time, and so does every later value that differs from the one before, with `ocel_changed_field` set to the attribute name: no value is shown before it was set. Tools such as PM4Py build objects from the initial rows.
- **Type names.** Event and object types keep their names (for example `cross-referenced`). Only the table names (`ocel_type_map`) are lowercased, with spaces and hyphens replaced by underscores. A type whose table name would be that of another type, or one of the format's own tables (`event_object`, `object_object` and the type maps), gets `_2` appended (or `_3`, and so on). Attribute names are kept as they are, spaces included.
- **What OCEL 2.0 cannot hold.** OCEL 2.0 needs a time for every event and a type for every event and object. Events and objects without them are left out, with the relations to them, relations to events or objects that do not exist and relations without a qualifier, and a warning gives their numbers. A table of the input with a row without an id, or with two rows with the same id, stops the export with an error before anything is written.
- **Failures.** If writing `sqlite_db` fails, a file that the export created is removed again, and an existing file loses the tables written to it, so that no half-written log is left.

### ⚠️ Information loss
Below is a list of information that is lost when exporting to OCEL 2.0.
- Since dynamic object-to-object relations are not supported by OCEL 2.0, each source, target and qualifier that was ever related gives one row, also when the relation was removed later (an assignee who was unassigned, for example). Changes to object-to-object relations over time are therefore not exported.
- Since event-to-object-attribute-value relations are not supported by OCEL 2.0, they are not exported.

### ℹ️ More information on OCEL 2.0

- The OCEL 2.0 standard is defined in [OCEL (Object-Centric Event Log) 2.0 Specification](https://www.ocel-standard.org/2.0/ocel20_specification.pdf).
- To explore event logs in the **OCEL 2.0 format**, you can use [OCPQ](https://ocpq.aarkue.eu/) or [Ocelot](https://ocelot.pm/about).
