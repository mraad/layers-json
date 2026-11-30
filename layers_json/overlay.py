"""Authored knowledge every writer applies, and ``layers-json suggest`` to propose it.

What a person or an agent decides lives in one file, ``layers.overlay.json``; generated
files are never edited by hand::

    {"layers": {"Wells": {"columns": {"water_depth": {"unit": "meters"}},
                          "valid_time": {"start": "entry_date", "end": "completion_date"},
                          "periods": {...}, "primary_key": [...], "unique_keys": [[...]],
                          "fields": [{"name", "expression", "datatype"}],
                          "derived_from": {"clinic": "..."}}},
     "datasets": [<Ossie dataset>], "relationships": [<Ossie geo relationship>]}

Column overrides (alias, description, unit, hints) change every output, Layers.json
included, the way geo-ontology's ``Layers.overlay.json`` does; that older
``{layer: {column: {alias, utype, hints}}}`` form is accepted as is. Everything else
reaches the Ossie model only (``layers_json.ossie``).

``suggest`` never writes the overlay. It writes candidates with their evidence to
``layers.overlay.suggested.json``; accepting one is a person's or an agent's edit.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

TOP_KEYS = {"layers", "datasets", "relationships"}
LAYER_KEYS = {
    "columns",
    "valid_time",
    "periods",
    "primary_key",
    "unique_keys",
    "fields",
    "derived_from",
}
COLUMN_KEYS = {"alias", "description", "unit", "hints"}
SUGGESTED = "layers.overlay.suggested.json"


# ---------------------------------------------------------------------------
# Loading and column overrides
# ---------------------------------------------------------------------------
def _object(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"overlay: {where} must be an object")
    return value


def _known(obj: dict, keys: set[str], where: str) -> None:
    if extra := set(obj) - keys:
        raise ValueError(f"overlay: {where} has unknown keys {sorted(extra)}")


def load(path: Path) -> dict:
    """The overlay at ``path`` in the current form, its shape checked.

    Names are checked against the catalog when applied; the Ossie writer's
    ``check`` validates what reaches the model.
    """
    doc = _object(json.loads(Path(path).read_text(encoding="utf-8")), str(path))
    if doc and not TOP_KEYS & set(doc):  # geo-ontology's {layer: {column: {...}}}
        doc = {
            "layers": {
                layer: {
                    "columns": {
                        column: {("unit" if k == "utype" else k): v for k, v in fix.items()}
                        for column, fix in _object(columns, layer).items()
                    }
                }
                for layer, columns in doc.items()
            }
        }
    _known(doc, TOP_KEYS, str(path))
    for layer, entry in _object(doc.get("layers", {}), "layers").items():
        _known(_object(entry, f"layer {layer!r}"), LAYER_KEYS, f"layer {layer!r}")
        for column, fix in _object(entry.get("columns", {}), f"{layer}.columns").items():
            _known(_object(fix, f"{layer}.{column}"), COLUMN_KEYS, f"{layer}.{column}")
            if "hints" in fix and not (
                isinstance(fix["hints"], list) and all(isinstance(h, str) for h in fix["hints"])
            ):
                raise ValueError(f"overlay: {layer}.{column}.hints must be a list of strings")
    for key in ("datasets", "relationships"):
        if not isinstance(doc.get(key, []), list):
            raise ValueError(f"overlay: {key} must be a list")
    return doc


def apply_columns(layers, authored: dict, known: set[str] | None = None) -> None:
    """Apply column overrides to the described ``Layer`` objects, in place.

    ``known`` is every layer the map has. A layer it names that was not selected
    (``--include``) is passed over; a name the map does not have is an error.
    """
    by_name = {layer.name: layer for layer in layers}
    for name, entry in authored.get("layers", {}).items():
        layer = by_name.get(name)
        if layer is None:
            if known is not None and name in known:
                continue
            raise ValueError(f"overlay: the catalog has no layer named {name!r}")
        columns = {column.name: column for column in layer.columns}
        for column_name, fix in entry.get("columns", {}).items():
            column = columns.get(column_name)
            if column is None:
                raise ValueError(f"overlay: layer {name!r} has no column {column_name!r}")
            if "alias" in fix:
                column.alias = fix["alias"]
            if "unit" in fix:
                column.utype = fix["unit"]
            if "hints" in fix:
                column.hints = list(fix["hints"])
            if "description" in fix:
                column.description = fix["description"]


# ---------------------------------------------------------------------------
# suggest
# ---------------------------------------------------------------------------
START = {"begin", "start", "entry", "effective", "from", "open", "spud", "issue"}
END = {"end", "stop", "completion", "complete", "expiration", "expiry", "to", "close", "finish"}
DATE_DTYPES = {"Date", "DateOnly", "TimestampOffset"}
# Last name token -> unit. A suggestion, so a wrong guess costs a reviewer one look.
UNIT_SUFFIX = {
    "km": "km",
    "kilometers": "km",
    "mile": "mile",
    "miles": "mile",
    "acre": "acre",
    "acres": "acre",
    "ft": "ft",
    "feet": "ft",
    "meters": "m",
    "metres": "m",
    "sqkm": "km2",
    "km2": "km2",
    "pct": "percent",
    "percent": "percent",
    "hours": "h",
    "hrs": "h",
    "minutes": "min",
    "days": "day",
    "bbl": "bbl",
    "mcf": "mcf",
}
KEY_DTYPES = {"String", "Integer", "SmallInteger", "BigInteger"}
EXACT_DISTINCT_ROWS = 1_000_000


def _tokens(name: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]


def _periods(layer) -> list[dict]:
    """Start/end column pairs by name; a date stored as text is suggested with a CAST field."""
    dated = [c for c in layer.columns if c.dtype in DATE_DTYPES or "date" in _tokens(c.name)]
    found = []
    for s in dated:
        s_tokens = _tokens(s.name)
        if not START & set(s_tokens):
            continue
        for e in dated:
            e_tokens = _tokens(e.name)
            if e is s or not END & set(e_tokens):
                continue
            s_stem, e_stem = set(s_tokens) - START, set(e_tokens) - END
            if s_stem <= e_stem or e_stem <= s_stem:
                found.append({"start": s, "end": e})
    return found


def _schema_suggestions(layer) -> list[dict]:
    out = []
    pairs = _periods(layer)
    for pair in pairs:
        start, end = pair["start"], pair["end"]
        typed = start.dtype in DATE_DTYPES and end.dtype in DATE_DTYPES
        value = {"start": start.name, "end": end.name}
        evidence = f"{start.name} ({start.dtype}) and {end.name} ({end.dtype}) pair by name"
        if not typed:
            evidence += "; text dates need computed fields before they can bound valid time"
            for column in (start, end):
                if column.dtype not in DATE_DTYPES:
                    out.append(
                        {
                            "kind": "field",
                            "path": ["layers", layer.name, "fields"],
                            "value": {
                                "name": f"{column.name}_as_date",
                                "expression": f"CAST({column.name} AS DATE)",
                                "datatype": "Date",
                            },
                            "evidence": f"{column.name} holds dates as {column.dtype}",
                        }
                    )
            value = {"start": f"{start.name}_as_date", "end": f"{end.name}_as_date"}
        out.append(
            {
                "kind": "period",
                "path": ["layers", layer.name, "periods", f"{start.name}..{end.name}"],
                "value": value,
                "evidence": evidence,
            }
        )
        if len(pairs) == 1:
            out.append(
                {
                    "kind": "valid_time",
                    "path": ["layers", layer.name, "valid_time"],
                    "value": value,
                    "evidence": f"the only start/end pair: {evidence}",
                }
            )
    names = {c.name.casefold(): c for c in layer.columns}
    for column in layer.columns:
        if column.utype:
            continue
        unit, evidence = None, ""
        tokens = _tokens(column.name)
        uom = names.get(f"{column.name}_uom".casefold()) or names.get(
            f"{column.name}_unit".casefold()
        )
        if uom is not None and len(uom.values) == 1:
            unit, evidence = uom.values[0], f"{uom.name} holds the single value {uom.values[0]!r}"
        elif len(tokens) > 1 and tokens[-1] in UNIT_SUFFIX:
            unit, evidence = UNIT_SUFFIX[tokens[-1]], f"name suffix _{tokens[-1]}"
        if unit:
            out.append(
                {
                    "kind": "unit",
                    "path": ["layers", layer.name, "columns", column.name, "unit"],
                    "value": unit,
                    "evidence": evidence,
                }
            )
    return out


def _ddb_suggestions(layers, ddb: Path, threshold: float) -> list[dict]:
    """Unique single columns as keys, and inclusion dependencies into them, from the data."""
    from layers_json.duckdb_export import quote
    from layers_json.ossie import fetch_one, open_ddb

    out = []
    con, tables, pks = open_ddb(ddb)
    try:
        unique: list[tuple] = []  # (layer, column, table, quoted column, distinct values)
        for layer in layers:
            table = tables.get((layer.table_name or "").casefold())
            if table is None:
                continue
            real = {
                n.casefold(): n
                for (n,) in con.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'main' AND table_name = ?",
                    [table],
                ).fetchall()
            }
            pk = {c.casefold() for c in pks.get(table, [])}
            columns = [
                c
                for c in layer.columns
                if c.dtype in KEY_DTYPES
                and c.name.casefold() in real
                and c.name.casefold() not in pk
            ]
            if not columns:
                continue
            rows = fetch_one(con, f"SELECT count(*) FROM {quote(table)}")[0]
            # HyperLogLog reads 132 distinct codes as 117, so a small table is
            # counted exactly in one scan. A large one is prefiltered approximately,
            # so dozens of exact hash sets over millions of rows are never built at once.
            exact_scan = rows <= EXACT_DISTINCT_ROWS
            distinct = "count(DISTINCT {})" if exact_scan else "approx_count_distinct({})"
            q = ", ".join(
                f"count({quote(real[c.name.casefold()])}), "
                + distinct.format(quote(real[c.name.casefold()]))
                for c in columns
            )
            row = fetch_one(con, f"SELECT {q} FROM {quote(table)}")
            for i, column in enumerate(columns):
                filled, found = row[2 * i], row[2 * i + 1]
                if not rows or filled != rows or found < (1 if exact_scan else 0.8) * rows:
                    continue
                name = quote(real[column.name.casefold()])
                if not exact_scan:
                    exact = fetch_one(con, f"SELECT count(DISTINCT {name}) FROM {quote(table)}")
                    if exact[0] != rows:
                        continue
                out.append(
                    {
                        "kind": "unique_key",
                        "path": ["layers", layer.name, "unique_keys"],
                        "value": [column.name],
                        "evidence": f"{rows} distinct values in {rows} rows, no nulls",
                    }
                )
                if column.dtype == "String" and rows <= 200_000:
                    values = {
                        v for (v,) in con.execute(f"SELECT {name} FROM {quote(table)}").fetchall()
                    }
                    unique.append((layer, column, table, name, values))

        for to_layer, to_column, to_table, to_name, values in unique:
            for layer in layers:
                table = tables.get((layer.table_name or "").casefold())
                if layer is to_layer or table is None:
                    continue
                for column in layer.columns:
                    sampled = [v for v in column.values if v]
                    if column.dtype != "String" or len(sampled) < 2:
                        continue
                    if sum(v in values for v in sampled) < threshold * len(sampled):
                        continue
                    name = quote(column.name)
                    filled, matched = fetch_one(
                        con,
                        f"SELECT count({name}), count({name}) FILTER (WHERE {name} IN "
                        f"(SELECT {to_name} FROM {quote(to_table)})) FROM {quote(table)}",
                    )
                    if not filled or matched < threshold * filled:
                        continue
                    out.append(
                        {
                            "kind": "relationship",
                            "path": ["relationships"],
                            "value": {
                                "name": f"{layer.table_name}_{column.name}_{to_layer.table_name}",
                                "from": layer.name,
                                "to": to_layer.name,
                                "from_columns": [column.name],
                                "to_columns": [to_column.name],
                            },
                            "evidence": f"{matched} of {filled} non-null rows "
                            f"({matched / filled:.1%}) match {to_layer.name}.{to_column.name}, "
                            "a unique column",
                        }
                    )
    finally:
        con.close()
    return out


def suggest(layers, ddb: Path | None = None, threshold: float = 0.8) -> list[dict]:
    """Candidate overlay entries: ``{kind, path, value, evidence}``, ``path`` a key list."""
    out = [s for layer in layers for s in _schema_suggestions(layer)]
    if ddb is not None:
        out += _ddb_suggestions(layers, ddb, threshold)
    return out


def suggest_main(argv: list[str]) -> int:
    from layers_json import layers_from_aprx as reader

    parser = reader.build_parser(
        f"Suggest overlay entries (periods, units, keys, relationships) into {SUGGESTED}.",
        out_required=False,
    )
    parser.prog = "layers-json suggest"
    parser.add_argument("--ddb", type=Path, help="the DuckDB export, for keys and relationships")
    parser.add_argument("--threshold", type=float, default=0.8, help="minimum match rate")
    args = parser.parse_args(argv)
    reader.check_limits(parser, args)
    report: dict = {"command": "layers-json suggest"}
    try:
        layers = reader.read_layers(args, report)
        if not layers:
            return reader.finish(args, report, reader.EXIT_EMPTY, "Nothing to suggest from.")
        found = suggest(layers, args.ddb, args.threshold)
        out = args.out or args.aprx.parent
        text = json.dumps(found, indent=2, ensure_ascii=False) + "\n"
        code = reader.write_or_check({out / SUGGESTED: text}, report, check=args.check)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        report["error"] = str(exc)
        return reader.finish(args, report, reader.EXIT_ERROR)
    counts: dict[str, int] = {}
    for s in found:
        counts[s["kind"]] = counts.get(s["kind"], 0) + 1
    report["counts"] = counts
    return reader.finish(args, report, code, f"{len(found)} suggestions in {out / SUGGESTED}.")
