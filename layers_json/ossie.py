"""The catalog as an Apache Ossie semantic model (``layers-ossie``); Layers.json is its view.

Same reading as ``layers-json`` (``build_layers``), written as ``NAME.ossie.json``. JSON
is valid Ossie YAML, so the standard library writes it. The model uses the Ossie geo
core proposed in ossie-okf-layers (discussions #69 and #114), versioned as such until
Ossie accepts or changes it:

* a ``Geometry`` field with ``dimension.spatial {type, multi, srid}``;
* dataset ``valid_time {start, end, end_inclusive?} | {instant}``;
* relationships joined by key columns, a spatial predicate or a temporal predicate.

Field codes, ranges, units, domain kind, provenance and observed statistics travel in
the vendor-neutral ``OSSIE_GEO`` extension (``schemas/geo-profile.schema.json``). What
only ArcGIS needs stays in ``ESRI``, including what describes the File GDB rather
than the database the model points at (``uri_srid``, ``count``, ``extent``).

``srid``, ``primary_key`` and the observed statistics describe that database: with
``--ddb`` they are read from the DuckDB export (``sp_ref``, declared keys, one scan per
table). Fields and datasets Layers.json does not carry (unsampled columns, the key,
computed fields, overlay datasets) are marked ``ESRI {"view": false}``;
``model_to_layers`` leaves them out and regenerates Layers.json byte for byte. What
pruning drops (unsampled columns, layers with none) is also ``"sampled": false``, so the
OKF pages leave out the same columns and keep the key and authored fields.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

from layers_json import layers_from_aprx as reader
from layers_json import overlay
from layers_json.duckdb_export import GEOMETRY, quote, read_facts, table_facts

VERSION = "0.3.0.dev0"  # the Ossie version the model declares
# The geo core keys are a proposal to Ossie (#69/#114): models say which profile they use.
PROFILE = {"profile": "ossie-geo", "version": "0.1.0"}
ESRI, GEO = "ESRI", "OSSIE_GEO"
SCHEMAS = Path(__file__).resolve().parent / "schemas"

# Layers.json dtype -> Ossie DataType, and the default way back; anything else is kept in ESRI
DATATYPE = {
    "String": "String",
    "SmallInteger": "Integer",
    "Integer": "Integer",
    "BigInteger": "Integer",
    "Single": "Float",
    "Double": "Float",
    "Float": "Float",
    "Boolean": "Boolean",
    "Date": "DateTime",
    "DateOnly": "Date",
    "TimeOnly": "Time",
    "TimestampOffset": "DateTimeTz",
}
NATIVE = {
    "String": "String",
    "Integer": "Integer",
    "Float": "Double",
    "Boolean": "Boolean",
    "DateTime": "Date",
    "Date": "DateOnly",
    "Time": "TimeOnly",
    "DateTimeTz": "TimestampOffset",
}
TEMPORAL = {"Date", "DateTime", "DateTimeTz"}
# Layers.json stype -> dimension.spatial (type, multi)
STYPE = {
    "Point": ("point", False),
    "Multipoint": ("point", True),
    "Polyline": ("line", True),
    "Polygon": ("polygon", True),
}
LAYER_KEYS = {
    "name",
    "table_name",
    "geom_column",
    "geom_srid",
    "alias",
    "stype",
    "display",
    "subtype",
    "columns",
    "hints",
    "uri",
    "temporal",
}
COLUMN_KEYS = {"name", "alias", "dtype", "utype", "minmax", "keyval", "hints", "values"}


# ---------------------------------------------------------------------------
# Extensions
# ---------------------------------------------------------------------------
def _ext(obj: dict, vendor: str) -> dict | None:
    """The parsed data of ``obj``'s extension entry for ``vendor``, or None."""
    for entry in obj.get("nonportable_extensions") or []:
        if entry["vendor_name"] == vendor:
            return entry["data"]
    return None


def _with_ext(obj: dict, **by_vendor: dict) -> dict:
    exts = [{"vendor_name": v, "data": copy.deepcopy(d)} for v, d in by_vendor.items() if d]
    return obj | ({"nonportable_extensions": exts} if exts else {})


def _set_ext(obj: dict, vendor: str, **data: Any) -> None:
    """Merge the non-None ``data`` into ``obj``'s ``vendor`` entry, creating it if needed."""
    data = {k: v for k, v in data.items() if v is not None}
    if not data:
        return
    exts = obj.setdefault("nonportable_extensions", [])
    for entry in exts:
        if entry["vendor_name"] == vendor:
            entry["data"] |= copy.deepcopy(data)
            return
    exts.append({"vendor_name": vendor, "data": copy.deepcopy(data)})


def _cardinality(rel: dict) -> dict:
    """A predicate relationship (no key columns) is many-to-many; Ossie reads an absent
    cardinality as ManyToOne, so the model states it."""
    if "from_columns" in rel or "cardinality" in rel:
        return rel
    keys = list(rel)
    at = keys.index("to") + 1 if "to" in keys else len(keys)
    return dict(list(rel.items())[:at] + [("cardinality", "ManyToMany")] + list(rel.items())[at:])


def _first(obj: dict, *keys: str) -> dict:
    """``obj`` with ``keys`` moved to the front, for a reader of the JSON."""
    return {k: obj[k] for k in keys if k in obj} | obj


def _in_view(obj: dict) -> bool:
    return (_ext(obj, ESRI) or {}).get("view", True)


def _sampled(obj: dict) -> bool:
    """False for what pruning drops: a column with no sampled values, a layer with none."""
    return (_ext(obj, ESRI) or {}).get("sampled", True)


# ---------------------------------------------------------------------------
# Layers.json -> model
# ---------------------------------------------------------------------------
def _ai(alias: str, hints: list[str], values: list[str] | None = None) -> dict:
    """alias -> synonyms, hints -> instructions (one per line), sampled values -> sample_values."""
    if any("\n" in h for h in hints):
        raise ValueError(
            f"a hint contains a newline, which instructions use as the separator: {hints}"
        )
    ai: dict = {"synonyms": [alias]} if alias else {}
    if hints:
        ai["instructions"] = "\n".join(hints)
    if values:
        ai["sample_values"] = values
    return ai


def _expr(expression: str) -> dict:
    return {"sql": expression}


def _unknown(obj: dict, known: set[str], what: str) -> None:
    if extra := set(obj) - known:
        raise ValueError(
            f"{what} {obj.get('name')!r} has keys this mapping does not carry: {sorted(extra)}"
        )


def _field(col: dict) -> dict:
    _unknown(col, COLUMN_KEYS, "column")
    datatype = DATATYPE.get(col["dtype"], "Opaque")
    geo = {}
    if col.get("keyval"):
        geo["codes"] = [{"value": k, "label": v} for k, v in col["keyval"].items()]
    if col.get("minmax"):
        geo["range"] = col["minmax"]
    if col.get("utype") is not None:
        geo["unit"] = col["utype"]
    field = {"name": col["name"], "expression": _expr(col["name"]), "datatype": datatype}
    if ai := _ai(col["alias"], col["hints"], col.get("values")):
        field["ai_context"] = ai
    arcgis = {} if NATIVE.get(datatype) == col["dtype"] else {"dtype": col["dtype"]}
    return _with_ext(field, **{GEO: geo, ESRI: arcgis})


def _geometry_field(lay: dict, wkid: int | None) -> dict:
    kind, multi = STYPE[lay["stype"]]
    srid = lay.get("geom_srid", wkid)
    spatial = {"type": kind, "multi": multi} | ({"srid": srid} if srid is not None else {})
    name = lay.get("geom_column", GEOMETRY)
    field = {
        "name": name,
        "expression": _expr(name),
        "datatype": "Geometry",
        "dimension": {"spatial": spatial},
    }
    # which of the two keys Layers.json stated, so the view states them again
    return _with_ext(field, **{ESRI: {k: True for k in ("geom_column", "geom_srid") if k in lay}})


def _dataset(lay: dict, prefix: str, wkid: int | None, valid_time: dict | None) -> dict:
    _unknown(lay, LAYER_KEYS, "layer")
    table = lay.get("table_name")
    source = (f"{prefix}.{table}" if prefix else table) if table else lay["uri"]
    fields = [_field(c) for c in lay["columns"]]
    if lay["stype"] != "Table":
        fields.append(_geometry_field(lay, wkid))
    ds = {"name": lay["name"], "source": source}
    if ai := _ai(lay["alias"], lay["hints"]):
        ds["ai_context"] = ai
    ds["fields"] = fields
    if valid_time := valid_time or lay.get("temporal"):
        ds["valid_time"] = valid_time
    arcgis = {"uri": lay["uri"]} | ({} if table else {"service": True})
    arcgis |= {
        k: lay[v]
        for k, v in (("display_field", "display"), ("subtype_field", "subtype"))
        if lay[v] is not None
    }
    return _with_ext(ds, **{ESRI: arcgis})


def layers_to_model(
    layers: dict,
    name: str,
    source: str = "",
    wkid: int | None = None,
    temporal: dict[str, dict] | None = None,
    relations: list[dict] | None = None,
) -> dict:
    """The Ossie model of a Layers.json document.

    ``source`` is the ``database.schema`` prefix of table names, ``wkid`` the CRS of
    layers that do not state ``geom_srid``, ``temporal`` the valid time per layer,
    ``relations`` relationships in the geo core form.
    """
    temporal = temporal or {}
    if unknown := set(temporal) - {lay["name"] for lay in layers["layers"]}:
        raise ValueError(f"valid time names layers not in the catalog: {sorted(unknown)}")
    model = {
        "version": VERSION,
        "name": name,
        "datasets": [
            _dataset(lay, source, wkid, temporal.get(lay["name"])) for lay in layers["layers"]
        ],
    }
    if relations:
        model["relationships"] = [_cardinality(r) for r in relations]
    return _with_ext(model, **{ESRI: {"source_prefix": source} if source else {}, GEO: PROFILE})


# ---------------------------------------------------------------------------
# model -> Layers.json (the generated view)
# ---------------------------------------------------------------------------
def _context(obj: dict) -> dict:
    ai = obj.get("ai_context") or {}
    return ai if isinstance(ai, dict) else {"instructions": ai}


def _alias(ai: dict) -> str:
    return (ai.get("synonyms") or [""])[0]


def _hints(ai: dict) -> list[str]:
    return ai["instructions"].split("\n") if "instructions" in ai else []


def _column(field: dict) -> dict:
    arcgis, geo, ai = _ext(field, ESRI) or {}, _ext(field, GEO) or {}, _context(field)
    return {
        "name": field["name"],
        "alias": _alias(ai),
        "dtype": arcgis.get("dtype", NATIVE.get(field.get("datatype") or "", "String")),
        "utype": geo.get("unit"),
        "minmax": geo.get("range", []),
        "keyval": {c["value"]: c["label"] for c in geo.get("codes", [])},
        "hints": _hints(ai),
        "values": ai.get("sample_values", []),
    }


def _stype(geometry: dict | None) -> str:
    if geometry is None:
        return "Table"
    spatial = geometry["dimension"]["spatial"]
    shape = (spatial["type"], spatial.get("multi", False))
    by_shape = {v: k for k, v in STYPE.items()} | {
        ("line", False): "Polyline",
        ("polygon", False): "Polygon",
    }
    if shape not in by_shape:
        raise ValueError(
            f"{geometry['name']}: Layers.json has no stype for spatial type {spatial['type']!r}"
        )
    return by_shape[shape]


def _valid_fields(valid_time: dict) -> set[str]:
    """The field names of a valid time; ``end_inclusive`` is a flag, not a field."""
    return {v for k, v in valid_time.items() if k != "end_inclusive"}


def model_to_layers(model: dict) -> dict:
    """Layers.json regenerated from the model, in the key order of ``Layer.to_dict``."""
    if (
        model.get("version") != VERSION
    ):  # another version keeps its extensions elsewhere: no silent loss
        raise ValueError(
            f"the model declares Ossie {model.get('version')!r}; this reader takes {VERSION}. "
            "Write the model again from Layers.json."
        )
    prefix = (_ext(model, ESRI) or {}).get("source_prefix")
    layers = []
    for ds in model["datasets"]:
        if not _in_view(ds):
            continue
        arcgis, ai = _ext(ds, ESRI) or {}, _context(ds)
        geometry = next(
            (f for f in ds.get("fields", []) if "spatial" in (f.get("dimension") or {})), None
        )
        lay: dict[str, Any] = {"name": ds["name"]}
        if not arcgis.get("service"):
            lay["table_name"] = ds["source"].removeprefix(f"{prefix}.") if prefix else ds["source"]
        stated = (_ext(geometry, ESRI) or {}) if geometry else {}
        if geometry and stated.get("geom_column"):
            lay["geom_column"] = geometry["name"]
        if geometry and stated.get("geom_srid"):
            lay["geom_srid"] = geometry["dimension"]["spatial"]["srid"]
        lay |= {
            "alias": _alias(ai),
            "stype": _stype(geometry),
            "display": arcgis.get("display_field"),
            "subtype": arcgis.get("subtype_field"),
            "columns": [
                _column(f) for f in ds.get("fields", []) if f is not geometry and _in_view(f)
            ],
            "hints": _hints(ai),
            "uri": arcgis.get("uri", ""),
        }
        # Layers.json has no expressions: a valid time on a computed field stays in the model
        names = {c["name"] for c in lay["columns"]}
        if "valid_time" in ds and _valid_fields(ds["valid_time"]) <= names:
            lay["temporal"] = ds["valid_time"]
        layers.append(lay)
    return {"layers": layers}


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def profile_schema() -> dict:
    return json.loads((SCHEMAS / "geo-profile.schema.json").read_text(encoding="utf-8"))


def geo_schema() -> dict:
    """Upstream ``ossie-schema.json`` (642cb89) plus the geo core keys."""
    return json.loads((SCHEMAS / "ossie-geo-schema.json").read_text(encoding="utf-8"))


def _profile_validators() -> dict | None:
    try:
        from jsonschema import Draft202012Validator
    except ModuleNotFoundError:  # the CLI stays stdlib; the dev extra checks the profile
        return None
    defs = profile_schema()["$defs"]
    return {k: Draft202012Validator({"$ref": f"#/$defs/{k}", "$defs": defs}) for k in defs}


def check(model: dict) -> list[str]:
    """Semantic errors a JSON Schema cannot state.

    Geometry and spatial descriptor agree; keys, valid time and relation fields exist
    with the right types; ``OSSIE_GEO`` data matches the profile (when jsonschema is
    installed).
    """
    errors: list[str] = []
    profile = _profile_validators()
    if profile and (geo := _ext(model, GEO)) is not None:
        errors += [f"model: {GEO} {e.message}" for e in profile["model"].iter_errors(geo)]
    datasets = {ds["name"]: ds for ds in model.get("datasets", [])}
    fields = {n: {f["name"]: f for f in ds.get("fields", [])} for n, ds in datasets.items()}
    for n, ds in datasets.items():
        if profile and (geo := _ext(ds, GEO)) is not None:
            errors += [f"{n}: {GEO} {e.message}" for e in profile["dataset"].iter_errors(geo)]
        index = (_ext(ds, GEO) or {}).get("spatial_index") or {}
        if "field" in index and index["field"] not in fields[n]:
            errors.append(f"{n}: spatial_index names no field {index['field']!r}")
        for f in fields[n].values():
            if ("spatial" in (f.get("dimension") or {})) != (f.get("datatype") == "Geometry"):
                errors.append(
                    f"{n}.{f['name']}: datatype Geometry and dimension.spatial go together"
                )
            if profile and (geo := _ext(f, GEO)) is not None:
                errors += [
                    f"{n}.{f['name']}: {GEO} {e.message}" for e in profile["field"].iter_errors(geo)
                ]
        for role, name in (ds.get("valid_time") or {}).items():
            if role == "end_inclusive":
                continue
            if fields[n].get(name, {}).get("datatype") not in TEMPORAL:
                errors.append(
                    f"{n}: valid_time.{role} {name!r} is not a Date, DateTime or DateTimeTz field"
                )
        for metric in ds.get("metrics", []):  # one name, one meaning in an expression
            if metric["name"] in fields[n]:
                errors.append(f"{n}: metric {metric['name']!r} has the name of a field")
        keys = ([ds["primary_key"]] if "primary_key" in ds else []) + ds.get("unique_keys", [])
        for key in keys:
            if missing := [c for c in key if c not in fields[n]]:
                errors.append(f"{n}: key {key} names fields it does not have: {missing}")
    for rel in model.get("relationships", []):
        ends = (rel["from"], rel["to"])
        if missing := [e for e in ends if e not in datasets]:
            errors.append(f"relationship {rel['name']}: unknown datasets {missing}")
            continue
        for end, key in zip(ends, ("from_columns", "to_columns")):
            if missing := [c for c in rel.get(key, []) if c not in fields[end]]:
                errors.append(
                    f"relationship {rel['name']}: {key} {missing} are not fields of {end}"
                )
        if spatial := rel.get("spatial"):
            for end, key in zip(ends, ("from_field", "to_field")):
                if fields[end].get(spatial[key], {}).get("datatype") != "Geometry":
                    errors.append(
                        f"relationship {rel['name']}: spatial.{key} {spatial[key]!r} "
                        f"is not a Geometry field of {end}"
                    )
        if "temporal" in rel:
            errors += [
                f"relationship {rel['name']}: temporal needs valid_time on {end}"
                for end in dict.fromkeys(ends)
                if "valid_time" not in datasets[end]
            ]
    return errors


def validate(model: dict) -> list[str]:
    """Extended-schema errors, then ``check`` errors once the shape is right.

    Without jsonschema (the stdlib CLI) only ``check`` runs.
    """
    try:
        from jsonschema import Draft202012Validator
    except ModuleNotFoundError:
        return check(model)
    found = [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in Draft202012Validator(geo_schema()).iter_errors(model)
    ]
    return found or check(model)


# ---------------------------------------------------------------------------
# The database the model points at (A7)
# ---------------------------------------------------------------------------
def open_ddb(path: Path):
    """``(connection, {casefolded table: table}, {table: primary key})``, read-only."""
    if not Path(path).is_file():
        raise FileNotFoundError(f"no DuckDB database at {path}")
    try:
        import duckdb
    except ModuleNotFoundError as exc:
        raise RuntimeError("--ddb needs the duckdb extra: uv sync --extra duckdb") from exc
    con = duckdb.connect(str(path), read_only=True)
    tables = {
        t.casefold(): t
        for (t,) in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    pks = {
        t: list(cols)
        for t, cols in con.execute(
            "SELECT table_name, constraint_column_names FROM duckdb_constraints() "
            "WHERE schema_name = 'main' AND constraint_type = 'PRIMARY KEY'"
        ).fetchall()
    }
    return con, tables, pks


def fetch_one(con, sql: str) -> tuple:
    """The single row an aggregate query returns."""
    row = con.execute(sql).fetchone()
    assert row is not None, sql
    return row


def _layer_facts(facts: dict, layer, table: str, pk) -> dict:
    """A table's facts with column statistics keyed by the layer's column names."""
    stats = {name.casefold(): s for name, s in facts["columns"].items()}
    columns = {
        c.name: stats[c.name.casefold()] for c in layer.columns if c.name.casefold() in stats
    }
    return {"table": table, "primary_key": pk, **facts, "columns": columns}


def ddb_facts(path: Path, layers, max_values: int = 20) -> dict:
    """``{srid, tables: {layer name: facts}}`` from a DuckDB export, opened read-only.

    Facts the exporter recorded (``_layer_facts``) are used while the table still has
    the row count they were taken at; the rest are computed here, one scan per table.
    """
    con, tables, pks = open_ddb(path)
    try:
        srid = None
        if "sp_ref" in tables:
            row = con.execute(f"SELECT wkid FROM {quote(tables['sp_ref'])}").fetchone()
            srid = int(row[0]) if row and row[0] is not None else None
        try:
            con.execute("LOAD spatial")
            spatial = True
        except Exception as exc:  # duckdb.Error; the extent is simply absent
            reader.warn(f"no extents, DuckDB spatial did not load ({exc})")
            spatial = False
        recorded = read_facts(con)
        out: dict[str, Any] = {"srid": srid, "tables": {}}
        for layer in layers:
            table = tables.get((layer.table_name or "").casefold())
            if table is None:
                continue
            facts = recorded.get(table)
            if (
                facts is None
                or facts["row_count"] != fetch_one(con, f"SELECT count(*) FROM {quote(table)}")[0]
            ):
                facts = table_facts(
                    con,
                    table,
                    [c.name for c in layer.columns],
                    spatial=spatial,
                    max_values=max_values,
                )
            out["tables"][layer.name] = _layer_facts(facts, layer, table, pks.get(table))
    finally:
        con.close()
    return out


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------
def _enrich(ds: dict, layer, srid: int | None, db: dict | None) -> dict:
    """Add the facts Layers.json has no place for to one dataset."""
    fields = {f["name"]: f for f in ds["fields"]}
    for column in layer.columns:
        field = fields[column.name]
        if column.description:
            field["description"] = column.description
        facts = {k: v for k in ("match", "cast", "example") if (v := getattr(column, k))}
        if facts:
            field.setdefault("ai_context", {}).update(facts)
        stats = (db or {}).get("columns", {}).get(column.name)
        _set_ext(field, GEO, domain=column.domain, stats=stats)
        if not column.values:  # pruned from Layers.json and the OKF pages (F5)
            _set_ext(field, ESRI, view=False, sampled=False)
        fields[column.name] = _first(field, "name", "description")
    ds["fields"] = [fields[f["name"]] for f in ds["fields"]]

    geometry = next((f for f in ds["fields"] if f.get("datatype") == "Geometry"), None)
    if geometry is not None and (target := srid or layer.srid):
        geometry["dimension"]["spatial"]["srid"] = target

    key = (db or {}).get("primary_key") or ([layer.oid] if layer.oid else None)
    if key:
        for name in reversed(key):
            if name not in fields:
                # shortcut: a key the catalog does not list is taken as an integer OID,
                # which every ArcGIS export key is; read its type when another appears.
                ds["fields"].insert(
                    0,
                    _with_ext(
                        {"name": name, "expression": _expr(name), "datatype": "Integer"},
                        **{ESRI: {"view": False}},
                    ),
                )
        ds["primary_key"] = key
    if layer.summary:
        ds["description"] = layer.summary
    _set_ext(
        ds,
        ESRI,
        uri_srid=layer.srid,
        has_z=layer.has_z,
        count=layer.count,
        extent=layer.extent,
        **({} if any(c.values for c in layer.columns) else {"view": False, "sampled": False}),
    )
    if db:
        _set_ext(ds, GEO, row_count=db["row_count"], extent=db.get("extent"))
    return _first(ds, "name", "source", "description", "primary_key")


def apply_overlay(model: dict, authored: dict) -> None:
    """The overlay's model-only entries: valid time, periods, keys, computed fields,
    provenance, extra datasets and relationships. Layer names were checked against the
    map when the column overrides were applied."""
    datasets = {ds["name"]: ds for ds in model["datasets"]}
    for name, entry in authored.get("layers", {}).items():
        ds = datasets.get(name)
        if ds is None:  # a map layer not selected with --include
            continue
        for spec in entry.get("fields", []):
            if not isinstance(spec, dict) or not {"name", "expression"} <= set(spec):
                raise ValueError(f"overlay: {name}.fields entries need a name and an expression")
            field = {"name": spec["name"], "expression": _expr(spec["expression"])}
            field |= {k: spec[k] for k in ("datatype", "description") if k in spec}
            ds["fields"].append(_with_ext(field, **{ESRI: {"view": False}}))
        for key in ("valid_time", "primary_key", "unique_keys"):
            if key in entry:
                ds[key] = entry[key]
        if "periods" in entry:
            _set_ext(ds, GEO, periods=entry["periods"])
        fields = {f["name"]: f for f in ds["fields"]}
        for column, text in entry.get("derived_from", {}).items():
            if column not in fields:
                raise ValueError(f"overlay: {name}.derived_from names no field {column!r}")
            _set_ext(fields[column], GEO, derived_from=text)
    for extra in authored.get("datasets", []):
        extra = dict(extra)
        index = extra.pop("spatial_index", None)
        _set_ext(extra, ESRI, view=False)
        _set_ext(extra, GEO, spatial_index=index)
        model["datasets"].append(extra)
    if relationships := authored.get("relationships"):
        model.setdefault("relationships", []).extend(_cardinality(r) for r in relationships)


def build_model(
    layers,
    *,
    name: str,
    source: str = "",
    srid: int | None = None,
    ddb: Path | None = None,
    authored: dict | None = None,
    max_values: int = 20,
) -> dict:
    """The model of the unpruned ``layers`` ``build_layers`` returns."""
    model = layers_to_model({"layers": [layer.to_dict() for layer in layers]}, name, source)
    facts = ddb_facts(ddb, layers, max_values) if ddb else {"srid": None, "tables": {}}
    srid = srid or facts["srid"]
    model["datasets"] = [
        _enrich(ds, layer, srid, facts["tables"].get(layer.name))
        for ds, layer in zip(model["datasets"], layers)
    ]
    if authored:
        apply_overlay(model, authored)
    return model


# What a YAML 1.1 reader (PyYAML, Ossie's validator) refuses even inside a quoted
# scalar. JSON allows these raw, and sampled values carry them (mojibake in one project's
# addresses), so they go out as \u escapes: the same value, readable as YAML too.
NOT_YAML = re.compile("[^\x09\x0a\x0d\x20-\x7e\x85\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def yaml_safe(text: str) -> str:
    """JSON text with every character YAML forbids written as a \\u escape."""
    return NOT_YAML.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def dumps(model: dict) -> str:
    return yaml_safe(json.dumps(model, indent=2, ensure_ascii=False)) + "\n"


def model_from_args(args, report: dict) -> dict | None:
    """Read the project and build the model the parsed flags describe; None when empty."""
    layers = reader.read_layers(args, report)
    if not layers:
        return None
    reader.check_table_names(layers)
    source = (
        args.source if args.source is not None else (f"{args.ddb.stem}.main" if args.ddb else "")
    )
    model = build_model(
        layers,
        name=args.name or args.aprx.stem,
        source=source,
        srid=args.source_srid,
        ddb=args.ddb,
        authored=overlay.load(args.overlay) if args.overlay else None,
        max_values=args.max_values,
    )
    if errors := validate(model):
        raise ValueError("the model is not valid:\n  " + "\n  ".join(errors))
    if args.ddb:
        for message in export_warnings(model, args.ddb.name):
            reader.warn(message)
    return model


def export_warnings(model: dict, database: str) -> list[str]:
    """Map layers the database does not hold as the map shows them."""
    found = []
    for ds in model["datasets"]:
        arcgis, geo = _ext(ds, ESRI) or {}, _ext(ds, GEO) or {}
        if not arcgis.get("uri"):  # an overlay dataset: not on the map
            continue
        if "row_count" not in geo:
            found.append(f"{ds['name']}: {ds['source']} is not in {database}")
        elif arcgis.get("count") is not None and arcgis["count"] != geo["row_count"]:
            found.append(
                f"{ds['name']}: the map layer has {arcgis['count']:,} features but "
                f"{ds['source']} holds {geo['row_count']:,} rows; the export is out of date "
                "or was made without the layer's definition query"
            )
        for field in ds["fields"] if "row_count" in geo else []:
            data = _ext(field, GEO) or {}
            counts = (data.get("stats") or {}).get("value_counts")
            if not data.get("codes") or counts is None:
                continue
            # A numeric domain matches by value: code 16 names the stored 16.0.
            key = float if field.get("datatype") in ("Integer", "Float") else str
            codes = {key(c["value"]): str(c["value"]) for c in data["codes"]}
            unknown = [str(v) for v, _ in counts if key(v) not in codes]
            if not unknown:  # a code with no rows is only an unused domain value
                continue
            message = f"{ds['name']}.{field['name']}: values with no code: {', '.join(unknown)}"
            # value_counts keeps the most frequent values; they are all there when they add up
            if sum(n for _, n in counts) == geo["row_count"] - data["stats"]["nulls"]:
                seen = {key(v) for v, _ in counts}
                if unused := sorted(text for k, text in codes.items() if k not in seen):
                    message += f"; codes with no rows: {', '.join(unused)}"
            found.append(message + ". Hints built from the codes miss those rows")
    return found


def add_model_arguments(parser) -> None:
    parser.add_argument("--name", help="model name (default: the .aprx file name)")
    parser.add_argument(
        "--ddb",
        type=Path,
        help="the DuckDB export the model points at: its srid, keys and data facts",
    )
    parser.add_argument(
        "--source",
        help="DATABASE.SCHEMA prefix of table names (default: <ddb stem>.main, or none)",
    )
    parser.add_argument(
        "--source-srid",
        type=int,
        help="EPSG code of geometries in the database (default: the ddb's sp_ref, "
        "else each layer's own CRS)",
    )


def main(argv: list[str] | None = None) -> int:
    parser = reader.build_parser(
        "Write the catalog as an Apache Ossie semantic model, NAME.ossie.json.",
        out_required=False,
    )
    add_model_arguments(parser)
    args = parser.parse_args(argv)
    reader.check_limits(parser, args)
    report: dict[str, Any] = {"command": "layers-ossie"}
    try:
        model = model_from_args(args, report)
        if model is None:
            return reader.finish(
                args, report, reader.EXIT_EMPTY, "Did not find any feature layers to process :-("
            )
        target = (args.out or args.aprx.parent) / f"{model['name']}.ossie.json"
        report["counts"] = {
            "datasets": len(model["datasets"]),
            "fields": sum(len(ds.get("fields", [])) for ds in model["datasets"]),
            "relationships": len(model.get("relationships", [])),
        }
        code = reader.write_or_check({target: dumps(model)}, report, check=args.check)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        report["error"] = str(exc)
        return reader.finish(args, report, reader.EXIT_ERROR)
    if args.check:
        return reader.finish(args, report, code, reader.stale_message(report))
    return reader.finish(args, report, code, f"Saved {target}.")


if __name__ == "__main__":
    raise SystemExit(main())
