"""Shared Arrow conversion, DuckDB batch writes and data facts; no ArcPy dependency."""

import datetime as dt
import decimal
import json
import math

FACTS_TABLE = "_layer_facts"  # data facts recorded at export (A7); `--ddb` reads them first
GEOMETRY = "geometry"  # the geometry column both exporters write
VALUE_COUNTS_MAX_DISTINCT = 50
NUMERIC = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT",
           "UINTEGER", "UBIGINT", "FLOAT", "DOUBLE", "DECIMAL")  # fmt: skip
TEMPORAL_SQL = ("DATE", "TIMESTAMP", "TIME")
# Fields both project exporters leave out by default (matched case-insensitively);
# degree-based area/length and editor tracking carry no data meaning after export.
SKIP_FIELDS = ("Shape_Area", "Shape_Length", "created_date", "created_user", "edited_date",
               "edited_user", "last_edited_user", "last_edited_date")  # fmt: skip


def skip_fields(extra=()):
    """Casefolded field names to leave out: ``SKIP_FIELDS`` plus ``extra``."""
    return frozenset(name.casefold() for name in (*SKIP_FIELDS, *extra))


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def _plain(value):
    """A JSON value for a DuckDB min/max/value; None when JSON cannot carry it."""
    if isinstance(value, (dt.date, dt.time)):  # datetime is a date
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        value = float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _text(expr, dtype):
    """SQL casting ``expr`` to text; TIMESTAMPTZ in UTC, not the session time zone."""
    if dtype == "TIMESTAMP WITH TIME ZONE":
        return (
            f"CASE WHEN isfinite({expr}) THEN CAST(timezone('UTC', {expr}) AS VARCHAR) || '+00' "
            f"ELSE CAST({expr} AS VARCHAR) END"
        )
    return f"CAST({expr} AS VARCHAR)"


def table_facts(conn, table, columns=None, *, catalog=None, spatial=True, max_values=20):
    """Row count, extent and per-column statistics of one table (A7).

    One scan computes count, approximate distinct count, nulls and min/max for every
    column (or only ``columns``, matched case-insensitively); columns with at most
    ``VALUE_COUNTS_MAX_DISTINCT`` values add a GROUP BY for their frequencies. The
    extent needs DuckDB spatial loaded (``spatial``). ``catalog`` reads a table of an
    attached database. Column statistics are keyed by the table's own column names.
    """
    relation = f"{quote(catalog)}.main.{quote(table)}" if catalog else quote(table)
    found = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'main' AND table_name = ? AND table_catalog = coalesce(?, current_database()) "
        "ORDER BY ordinal_position",
        [table, catalog],
    ).fetchall()
    wanted = None if columns is None else {c.casefold() for c in columns}
    present = [
        (name, dtype)
        for name, dtype in found
        if not dtype.startswith("GEOMETRY") and (wanted is None or name.casefold() in wanted)
    ]
    parts = ["count(*)"]
    for name, dtype in present:
        q = quote(name)
        if dtype.startswith(NUMERIC):
            bounds = [f"min({q})", f"max({q})"]
        elif dtype.startswith(TEMPORAL_SQL):  # as text: TIMESTAMPTZ values need pytz in Python
            bounds = [_text(f"min({q})", dtype), _text(f"max({q})", dtype)]
        else:
            bounds = ["NULL", "NULL"]
        parts += [f"approx_count_distinct({q})", f"count({q})", *bounds]
    geometry = next(
        (n for n, t in found if n.casefold() == GEOMETRY and t.startswith("GEOMETRY")), None
    )
    with_extent = spatial and geometry is not None
    if with_extent:
        g = quote(geometry)
        parts += [f"min(ST_XMin({g}))", f"min(ST_YMin({g}))"]
        parts += [f"max(ST_XMax({g}))", f"max(ST_YMax({g}))"]
    row = conn.execute(f"SELECT {', '.join(parts)} FROM {relation}").fetchone()
    rows = row[0]
    facts = {"row_count": rows, "columns": {}}
    for i, (name, dtype) in enumerate(present):
        approx, filled, low, high = row[1 + 4 * i : 5 + 4 * i]
        stats = {"approx_distinct": approx, "nulls": rows - filled}
        low, high = _plain(low), _plain(high)
        if low is not None and high is not None:
            stats["min"], stats["max"] = low, high
        if max_values and 0 < approx <= VALUE_COUNTS_MAX_DISTINCT:
            q = quote(name)
            stats["value_counts"] = [
                [v, n]
                for v, n in conn.execute(
                    f"SELECT {_text(q, dtype)}, count(*) FROM {relation} WHERE {q} IS NOT NULL "
                    f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT {int(max_values)}"
                ).fetchall()
            ]
        facts["columns"][name] = stats
    if with_extent and row[-1] is not None:
        facts["extent"] = list(row[-4:])
    return facts


def write_facts(conn, table, facts):
    """Record one table's facts in ``FACTS_TABLE``, replacing an earlier record."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {FACTS_TABLE} (table_name VARCHAR PRIMARY KEY, facts JSON)"
    )
    conn.execute(f"INSERT OR REPLACE INTO {FACTS_TABLE} VALUES (?, ?)", [table, json.dumps(facts)])


def read_facts(conn):
    """``{table: facts}`` recorded by ``write_facts``; empty when the export has none."""
    if not conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = 'main' AND table_name = ? "
        "AND table_catalog = current_database()",
        [FACTS_TABLE],
    ).fetchone():
        return {}
    return {t: json.loads(f) for t, f in conn.execute(f"SELECT * FROM {FACTS_TABLE}").fetchall()}


def arrow_batch(rows, schema, pa):
    arrays = []
    for i, field in enumerate(schema):
        values = [row[i] for row in rows]
        if pa.types.is_string(field.type):
            values = [None if v is None else str(v) for v in values]
        elif pa.types.is_timestamp(field.type):
            values = [
                dt.datetime.combine(v, dt.time())
                if isinstance(v, dt.date) and not isinstance(v, dt.datetime)
                else v
                for v in values
            ]
        elif pa.types.is_time(field.type):
            values = [v.time() if isinstance(v, dt.datetime) else v for v in values]
        arrays.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)


def write_batch(conn, table, shape, batch, create, *, replace=False):
    conn.register("_aprx_batch", batch)
    try:
        command = "CREATE OR REPLACE TABLE" if replace else "CREATE TABLE"
        prefix = f"{command} {quote(table)} AS" if create else f"INSERT INTO {quote(table)}"
        selection = (
            f"* EXCLUDE ({quote(shape)}), ST_GeomFromWKB({quote(shape)}) AS geometry"
            if shape
            else "*"
        )
        conn.execute(f"{prefix} SELECT {selection} FROM _aprx_batch")
    finally:
        conn.unregister("_aprx_batch")


def arrow_types(pa):
    """ArcGIS attribute types supported by both DuckDB exporters."""
    return {
        "SmallInteger": pa.int16(),
        "Integer": pa.int32(),
        "BigInteger": pa.int64(),
        "OID": pa.int64(),
        "Single": pa.float32(),
        "Double": pa.float64(),
        "String": pa.string(),
        "GUID": pa.string(),
        "GlobalID": pa.string(),
        "XML": pa.string(),
        "Blob": pa.binary(),
        "Date": pa.timestamp("us"),
        "DateOnly": pa.date32(),
        "TimeOnly": pa.time64("us"),
        "TimestampOffset": pa.timestamp("us", tz="UTC"),
    }


def write_sp_ref(conn, wkid, text):
    """Record the export spatial reference beside the layer tables."""
    conn.execute("CREATE OR REPLACE TABLE sp_ref (wkid INTEGER, text VARCHAR)")
    conn.execute("INSERT INTO sp_ref VALUES (?, ?)", [wkid, text])


def create_indices(conn, table, oid, has_geometry):
    """Add the object-ID key and spatial index after all batches load."""
    if oid:
        conn.execute(f"ALTER TABLE {quote(table)} ADD PRIMARY KEY ({quote(oid)});")
    if has_geometry:
        conn.execute(
            f"CREATE INDEX {quote(table + '_rtree')} ON {quote(table)} USING RTREE (geometry);"
        )
