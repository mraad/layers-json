"""Export an ArcGIS Pro project to a sibling DuckDB with GDAL instead of ArcPy.

The off-Pro counterpart to ``layers-duckdb``, with the same output contract: one
table per map layer or standalone table (named as ``collect_items`` names them),
definition queries applied, EPSG:4326, a ``geometry`` column, the OID as primary
key, an R-tree, ``sp_ref``, ``_export_layers`` and ``_layer_facts``. The project
is read from its CIM (``inspect_project``) and rows through host ``ogr2ogr``.

Differences from the ArcPy exporter: PROJ picks the datum transformation, Z
values are not transformed vertically, and enterprise (SDE) layers are skipped.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from layers_json.aprx_to_duckdb import publish, table_name
from layers_json.duckdb_export import (
    FACTS_TABLE,
    SKIP_FIELDS,
    quote,
    skip_fields,
    table_facts,
    write_facts,
    write_sp_ref,
)
from layers_json.layers_from_aprx import finish, inspect_project, require_gdal


def collect_items(inspected, map_name=None):
    """``(items, skipped)`` from an ``inspect_project`` result, in map order."""
    maps = [m for m in inspected["maps"] if map_name is None or m["name"] == map_name]
    if not maps:
        raise ValueError(f"No maps matched {map_name!r}")
    items, skipped, used = [], [], {"sp_ref", "_export_layers", FACTS_TABLE}
    for m in maps:
        for s in m["skipped"]:
            skipped.append(
                {"map": m["name"], "layer": s["name"], "status": "skipped", "reason": s["reason"]}
            )
        for row in m["layers"]:
            info = {"map": m["name"], "layer": row["long_name"]}
            reason = row.get("skip") or (row["kind"] != "filegdb" and f"{row['kind']} workspace")
            if reason:
                skipped.append(dict(info, status="skipped", reason=reason))
                continue
            items.append(dict(row, **info, table=table_name(row["name"], used)))
    if not items:
        raise ValueError("No file geodatabase layers or tables found")
    return items, skipped


def export_layer(conn, item, temp, skip=frozenset()):
    """Write one layer as a table without ``skip`` fields; returns its ``_export_layers`` entry."""
    from osgeo import ogr

    where = item.get("definition_query") or ""
    ds = ogr.Open(item["workspace"])
    src = ds.GetLayerByName(item["dataset"])
    if src is None:
        raise ValueError(f"{item['dataset']} not found in {item['workspace']}")
    if where:
        src.SetAttributeFilter(where)
    expected, oid = src.GetFeatureCount(), src.GetFIDColumn() or "OBJECTID"
    has_geometry = src.GetGeomType() != ogr.wkbNone
    if has_geometry and src.GetSpatialRef() is None:
        raise ValueError("Unknown source coordinate system")
    ds = src = None

    # GPKG staging: GDAL's Parquet writer fails on coded-domain fields holding nulls.
    staged = Path(temp) / f"{item['table']}.gpkg"
    # OGR SQL drops field aliases, which GPKG needs unique per table (a GDB can give several
    # fields the same alias); domains, types, FIDs and Z/M survive.
    sql = f'SELECT * FROM "{item["dataset"].replace(chr(34), chr(34) * 2)}"'
    sql += f" WHERE {where}" if where else ""
    args = ["ogr2ogr", "-q", "-f", "GPKG", str(staged), item["workspace"], "-sql", sql]
    args += ["-nln", "t", "-preserve_fid", "-lco", f"FID={oid}", "-lco", "SPATIAL_INDEX=NO"]
    # layer_dim: reprojecting a compound CRS to 2D EPSG:4326 would otherwise drop Z.
    # CONVERT_TO_LINEAR: DuckDB spatial cannot read curves (true-arc MULTISURFACE polygons).
    args += (
        ["-t_srs", "EPSG:4326", "-dim", "layer_dim", "-nlt", "CONVERT_TO_LINEAR"]
        if has_geometry
        else []
    )
    subprocess.run(args, check=True)

    read = f"ST_Read('{str(staged).replace(chr(39), chr(39) * 2)}', layer='t')"
    cols = {c: d for c, d, *_ in conn.execute(f"DESCRIBE SELECT * FROM {read}").fetchall()}
    geo = [c for c, d in cols.items() if d.startswith("GEOMETRY")]
    dropped = [c for c in cols if c.casefold() in skip and c != oid and c not in geo]
    cols = {c: d for c, d in cols.items() if c not in dropped}
    if any(c.casefold() == "geometry" for c in cols if c not in geo):
        raise ValueError("Field 'geometry' collides with the geometry column")
    # FGDB dates are naive; GPKG returns them as UTC TIMESTAMPTZ (the session is UTC).
    select = [
        f"{quote(c)}::GEOMETRY AS geometry"
        if c in geo
        else f"{quote(c)}::TIMESTAMP AS {quote(c)}"
        if d == "TIMESTAMP WITH TIME ZONE"
        else quote(c)
        for c, d in cols.items()
    ]
    qt = quote(item["table"])
    conn.execute(f"CREATE TABLE {qt} AS SELECT {', '.join(select)} FROM {read}")
    staged.unlink()  # keep peak temp disk use to one layer, not the whole project
    actual = conn.execute(f"SELECT count(*) FROM {qt}").fetchone()[0]
    if actual != expected:
        raise RuntimeError(f"Source count {expected}, exported {actual}")
    if oid in cols:
        conn.execute(f"ALTER TABLE {qt} ADD PRIMARY KEY ({quote(oid)})")
    if geo:
        conn.execute(
            f"CREATE INDEX {quote(item['table'] + '_rtree')} ON {qt} USING RTREE (geometry)"
        )
    write_facts(conn, item["table"], table_facts(conn, item["table"]))
    info = {
        "map": item["map"],
        "layer": item["layer"],
        "table": item["table"],
        "source": f"{item['workspace']}/{item['dataset']}",
        "definition_query": where,
        "status": "exported",
        "rows": actual,
        "exporter": "gdal",
        "skipped_fields": dropped,
    }
    if geo:
        info["null_geometries"] = conn.execute(
            f"SELECT count(*) FROM {qt} WHERE geometry IS NULL"
        ).fetchone()[0]
    return info


def export_project(aprx, *, overwrite=False, map_name=None, report=None, extra_skip=()):
    """Export every file-geodatabase layer and table without ``SKIP_FIELDS`` and
    ``extra_skip``; ``report`` receives what was written."""
    skip = skip_fields(extra_skip)
    import duckdb
    from osgeo import ogr, osr

    ogr.UseExceptions()
    aprx = Path(aprx).expanduser().resolve()
    if aprx.suffix.lower() != ".aprx" or not aprx.is_file():
        raise ValueError(f"Expected an existing .aprx file: {aprx}")
    if shutil.which("ogr2ogr") is None:
        raise RuntimeError("ogr2ogr is not on PATH (brew install gdal)")
    output = aprx.with_suffix(".duckdb")
    if output.exists() and not overwrite:
        raise FileExistsError(f"{output} exists; use --overwrite to replace it")
    items, skipped = collect_items(inspect_project(aprx), map_name)
    print(f"{len(items)} tables to export to {output}; {len(skipped)} skipped.", file=sys.stderr)
    wgs84 = osr.SpatialReference()
    wgs84.ImportFromEPSG(4326)
    summary = []
    # Stage beside the destination; publish only after every layer and index succeeds.
    with TemporaryDirectory(prefix=".aprx-duckdb-", dir=aprx.parent) as temp:
        staged = Path(temp) / output.name
        with duckdb.connect(str(staged)) as conn:
            try:
                conn.execute("LOAD spatial")
            except duckdb.Error:
                conn.execute("INSTALL spatial")
                conn.execute("LOAD spatial")
            conn.execute("SET TimeZone = 'UTC'")
            write_sp_ref(conn, 4326, wgs84.ExportToWkt())
            conn.execute("CREATE TABLE _export_layers (metadata JSON)")
            for item in items:
                try:
                    result = export_layer(conn, item, temp, skip)
                except Exception as exc:
                    raise RuntimeError(f"{item['map']}/{item['layer']}: {exc}") from exc
                summary.append(result)
                print(f"  {result['table']}: {result['rows']:,} rows", file=sys.stderr)
            for entry in [*summary, *skipped]:
                conn.execute("INSERT INTO _export_layers VALUES (?)", [json.dumps(entry)])
            conn.execute("CHECKPOINT")
        publish(staged, output, overwrite)
    if report is not None:
        report.update(
            written=[str(output)],
            skipped=skipped,
            counts={"tables": len(summary), "rows": sum(x["rows"] for x in summary)},
            tables=[{"table": x["table"], "layer": x["layer"], "rows": x["rows"]} for x in summary],
        )
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Export APRX layers and tables to a sibling .duckdb with GDAL (no ArcPy)."
    )
    parser.add_argument("aprx", help="ArcGIS Pro project")
    parser.add_argument("--map", dest="map_name", help="Export only this map (default: every map)")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing database only after a successful export",
    )
    parser.add_argument(
        "--skip-fields",
        nargs="+",
        default=[],
        metavar="FIELD",
        help="more fields to leave out (case-insensitive), besides " + ", ".join(SKIP_FIELDS),
    )
    parser.add_argument(
        "--json", action="store_true", help="print one JSON report on stdout; progress on stderr"
    )
    args = parser.parse_args(argv)
    report: dict = {"command": "layers-duckdb-gdal"}
    try:
        require_gdal()
        output = export_project(
            args.aprx,
            overwrite=args.overwrite,
            map_name=args.map_name,
            report=report,
            extra_skip=args.skip_fields,
        )
        counts = report["counts"]
        return finish(
            args,
            report,
            0,
            f"Created {output} ({counts['tables']} tables, {counts['rows']:,} rows)",
        )
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        report["error"] = str(exc)
        return finish(args, report, 1, f"Export failed: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
