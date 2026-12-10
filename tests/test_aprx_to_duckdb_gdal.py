"""End to end: an OpenFileGDB written with OGR plus a CIM .aprx, exported without ArcPy."""

from __future__ import annotations

import json
import shutil
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

from layers_json import aprx_to_duckdb_gdal as export


def _cim(name, dataset, *, table=False, where=None):
    feature_table = {
        "dataConnection": {
            "type": "CIMStandardDataConnection",
            "workspaceFactory": "FileGDB",
            "workspaceConnectionString": "DATABASE=./Survey.gdb",
            "dataset": dataset,
        },
    }
    if where:
        feature_table["definitionExpression"] = where
    return {
        "type": "CIMStandaloneTable" if table else "CIMFeatureLayer",
        "name": name,
        "layerType": "Operational",
        "featureTable": feature_table,
    }


@pytest.fixture
def project(tmp_path: Path) -> Path:
    pytest.importorskip("duckdb")
    gdal = pytest.importorskip("osgeo.gdal")
    ogr = pytest.importorskip("osgeo.ogr")
    osr = pytest.importorskip("osgeo.osr")
    if shutil.which("ogr2ogr") is None:
        pytest.skip("needs host ogr2ogr")
    gdal.UseExceptions()
    ds = ogr.GetDriverByName("OpenFileGDB").CreateDataSource(str(tmp_path / "Survey.gdb"))
    # The coded domain with a null value is what GDAL's Parquet writer cannot stage.
    ds.AddFieldDomain(
        ogr.CreateCodedFieldDomain("dStatus", "", ogr.OFTInteger, ogr.OFSTNone, {1: "On", 2: "Off"})
    )
    sr = osr.SpatialReference()
    sr.ImportFromEPSG(3857)
    wells = ds.CreateLayer("Wellbores", srs=sr, geom_type=ogr.wkbPoint25D)
    status = ogr.FieldDefn("status", ogr.OFTInteger)
    status.SetDomainName("dStatus")
    wells.CreateField(status)
    wells.CreateField(ogr.FieldDefn("spud", ogr.OFTDateTime))
    wells.CreateField(ogr.FieldDefn("CREATED_USER", ogr.OFTString))  # skipped by default
    notes = ogr.FieldDefn("notes", ogr.OFTString)
    notes.SetAlternativeName("Label")  # same alias as remark: GPKG staging must not fail
    wells.CreateField(notes)
    remark = ogr.FieldDefn("remark", ogr.OFTString)
    remark.SetAlternativeName("Label")
    wells.CreateField(remark)
    for x, (code, spud) in enumerate([(1, (1990, 1, 2, 13)), (None, None), (2, None)]):
        f = ogr.Feature(wells.GetLayerDefn())
        if code is not None:
            f.SetField("status", code)
        if spud:
            f.SetField("spud", *spud, 0, 0, 0)
        f.SetGeometry(ogr.CreateGeometryFromWkt(f"POINT Z ({x * 1000} {x * 1000} {x + 5})"))
        wells.CreateFeature(f)
    # A true-arc polygon: DuckDB spatial cannot read curves, so staging must linearize it.
    parcels = ds.CreateLayer("Parcels", srs=sr, geom_type=ogr.wkbMultiPolygon)
    f = ogr.Feature(parcels.GetLayerDefn())
    f.SetGeometry(
        ogr.CreateGeometryFromWkt(
            "MULTISURFACE (CURVEPOLYGON (CIRCULARSTRING (0 0, 100 100, 200 0, 100 -100, 0 0)))"
        )
    )
    parcels.CreateFeature(f)
    owners = ds.CreateLayer("Owners", geom_type=ogr.wkbNone)
    owners.CreateField(ogr.FieldDefn("owner", ogr.OFTString))
    f = ogr.Feature(owners.GetLayerDefn())
    f.SetField("owner", "ACME")
    owners.CreateFeature(f)
    f = wells = parcels = owners = ds = None

    aprx = tmp_path / "Survey.aprx"
    with zipfile.ZipFile(aprx, "w") as archive:
        map_doc = {
            "type": "CIMMap",
            "name": "Map",
            "layers": [
                "CIMPATH=Map/Wells.json",
                "CIMPATH=Map/Active.json",
                "CIMPATH=Map/Parcels.json",
            ],
            "standaloneTables": ["CIMPATH=Map/Owners.json"],
        }
        archive.writestr("Map/Map.json", json.dumps(map_doc))
        archive.writestr("Map/Wells.json", json.dumps(_cim("Wells", "Wellbores")))
        # Same layer name as the first: the table gets a suffix, as layers-duckdb does.
        active = _cim("Wells", "Wellbores", where="status = 1")
        archive.writestr("Map/Active.json", json.dumps(active))
        archive.writestr("Map/Parcels.json", json.dumps(_cim("Parcels", "Parcels")))
        archive.writestr("Map/Owners.json", json.dumps(_cim("Owners", "Owners", table=True)))
    return aprx


def test_exports_layers_with_queries_keys_indexes_and_facts(project: Path, capsys) -> None:
    import duckdb

    assert export.main([str(project), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"] == {"tables": 4, "rows": 6}
    with duckdb.connect(str(project.with_suffix(".duckdb")), read_only=True) as conn:
        conn.execute("LOAD spatial")
        rows = {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                for t in ("Wells", "Wells_2", "Parcels", "Owners")}  # fmt: skip
        assert rows == {"Wells": 3, "Wells_2": 1, "Parcels": 1, "Owners": 1}
        kind = conn.execute("SELECT ST_GeometryType(geometry) FROM Parcels").fetchone()[0]
        assert kind in ("POLYGON", "MULTIPOLYGON")  # linearized, not a curve
        x, y, z, spud, status = conn.execute(
            "SELECT ST_X(geometry), ST_Y(geometry), ST_Z(geometry), spud, status "
            "FROM Wells WHERE objectid = 1"
        ).fetchone()
        assert (round(x, 6), round(y, 6), z) == (0, 0, 5)
        assert spud == datetime(1990, 1, 2, 13)  # naive, not shifted by a time zone
        assert status == 1
        assert conn.execute("SELECT count(*) FROM Wells WHERE status IS NULL").fetchone()[0] == 1
        assert (
            round(
                conn.execute("SELECT ST_Y(geometry) FROM Wells WHERE objectid = 3").fetchone()[0], 3
            )
            == 0.018
        )
        assert conn.execute("SELECT wkid FROM sp_ref").fetchall() == [(4326,)]
        indexes = {r[0] for r in conn.execute("SELECT index_name FROM duckdb_indexes()").fetchall()}
        assert indexes == {"Wells_rtree", "Wells_2_rtree", "Parcels_rtree"}
        keys = conn.execute(
            "SELECT table_name, constraint_column_names FROM duckdb_constraints() "
            "WHERE constraint_type = 'PRIMARY KEY' AND table_name != '_layer_facts' ORDER BY 1"
        ).fetchall()
        assert [(t, [c.casefold() for c in cols]) for t, cols in keys] == [
            ("Owners", ["objectid"]), ("Parcels", ["objectid"]), ("Wells", ["objectid"]),
            ("Wells_2", ["objectid"]),
        ]  # fmt: skip
        meta = [json.loads(r[0]) for r in conn.execute("SELECT * FROM _export_layers").fetchall()]
        assert [m["definition_query"] for m in meta] == ["", "status = 1", "", ""]
        assert conn.execute("SELECT count(*) FROM _layer_facts").fetchone()[0] == 4
    assert not list(project.parent.glob(".aprx-duckdb-*"))


def test_skips_default_and_extra_fields_case_insensitively(project: Path, capsys) -> None:
    import duckdb

    assert export.main([str(project), "--json", "--map", "Map", "--skip-fields", "NOTES"]) == 0
    with duckdb.connect(str(project.with_suffix(".duckdb")), read_only=True) as conn:
        cols = [r[0].casefold() for r in conn.execute("DESCRIBE Wells").fetchall()]
        assert "created_user" not in cols and "notes" not in cols
        assert {"objectid", "status", "spud", "geometry"} <= set(cols)
        meta = json.loads(conn.execute("SELECT * FROM _export_layers LIMIT 1").fetchone()[0])
        assert sorted(meta["skipped_fields"]) == ["CREATED_USER", "notes"]


def test_refuses_to_replace_without_overwrite(project: Path, capsys) -> None:
    out = project.with_suffix(".duckdb")
    out.write_text("keep")
    assert export.main([str(project)]) == 1
    assert "use --overwrite" in capsys.readouterr().err
    assert out.read_text() == "keep"


def test_skips_enterprise_and_missing_workspaces() -> None:
    def row(name, kind="filegdb", **extra):
        return {
            "name": name,
            "long_name": name,
            "kind": kind,
            "workspace": "w",
            "dataset": name,
            **extra,
        }

    inspected = {"maps": [{"name": "Map", "skipped": [{"name": "Svc", "reason": "unsupported workspace"}],
                           "layers": [row("A"), row("B", "sde"), row("C", skip="cannot open w")]}]}  # fmt: skip
    items, skipped = export.collect_items(inspected)
    assert [i["table"] for i in items] == ["A"]
    assert [(s["layer"], s["reason"]) for s in skipped] == [
        ("Svc", "unsupported workspace"), ("B", "sde workspace"), ("C", "cannot open w"),
    ]  # fmt: skip
    with pytest.raises(ValueError, match="No maps"):
        export.collect_items(inspected, "Other")
