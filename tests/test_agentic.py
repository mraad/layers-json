"""The facts, the Ossie model, the overlay, suggest, search, MCP and the agent CLI surface.

A small real project (an OpenFileGDB written with OGR plus a CIM .aprx) drives the
reader end to end; the prototype's negative cases run on a hand-built Layers.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import zipfile
from pathlib import Path

import pytest

from layers_json import catalog, layers_from_aprx, ossie, overlay, search
from layers_json import okf_from_aprx as okf

jsonschema = pytest.importorskip("jsonschema")


# ---------------------------------------------------------------------------
# A real project: Survey.gdb + Survey.aprx
# ---------------------------------------------------------------------------
def _cim(name: str, dataset: str, fields: list[str], *, table: bool = False) -> dict:
    return {
        "type": "CIMStandaloneTable" if table else "CIMFeatureLayer",
        "name": name,
        "layerType": "Operational",
        "featureTable": {
            "displayField": fields[0],
            "fieldDescriptions": [{"fieldName": f, "alias": f, "visible": True} for f in fields],
            "dataConnection": {
                "type": "CIMStandardDataConnection",
                "workspaceFactory": "FileGDB",
                "workspaceConnectionString": "DATABASE=./Survey.gdb",
                "dataset": dataset,
            },
        },
    }


@pytest.fixture
def project(tmp_path: Path) -> Path:
    pytest.importorskip("osgeo.gdal").UseExceptions()
    ogr = pytest.importorskip("osgeo.ogr")
    osr = pytest.importorskip("osgeo.osr")
    ds = ogr.GetDriverByName("OpenFileGDB").CreateDataSource(str(tmp_path / "Survey.gdb"))
    sr = osr.SpatialReference()
    sr.ImportFromEPSG(4326)
    wells = ds.CreateLayer("Wellbores", srs=sr, geom_type=ogr.wkbPoint)
    for name, kind in (
        ("well_name", ogr.OFTString),
        ("status", ogr.OFTString),
        ("owner", ogr.OFTString),
        ("water_depth_ft", ogr.OFTReal),
        ("spud_date", ogr.OFTDateTime),
        ("end_date", ogr.OFTDateTime),
        ("notes", ogr.OFTString),
    ):
        wells.CreateField(ogr.FieldDefn(name, kind))
    rows = [("Alpha", "ACTIVE", "ACME", 110.0, (1990, 1, 2)), ("Beta", "IDLE", "BOLT", 70.0, None)]
    for x, (name, status, owner, depth, spud) in enumerate(rows):
        f = ogr.Feature(wells.GetLayerDefn())
        f.SetField("well_name", name)
        f.SetField("status", status)
        f.SetField("owner", owner)
        f.SetField("water_depth_ft", depth)
        if spud:
            f.SetField("spud_date", *spud, 0, 0, 0, 0)
            f.SetField("end_date", spud[0] + 1, 1, 1, 0, 0, 0, 0)
        f.SetGeometry(ogr.CreateGeometryFromWkt(f"POINT ({x} {x + 1})"))
        wells.CreateFeature(f)
    owners = ds.CreateLayer("Owners", geom_type=ogr.wkbNone)
    for name in ("owner_code", "owner_name"):
        owners.CreateField(ogr.FieldDefn(name, ogr.OFTString))
    for code, name in (("ACME", "Acme Drilling"), ("BOLT", "Bolt Energy")):
        f = ogr.Feature(owners.GetLayerDefn())
        f.SetField("owner_code", code)
        f.SetField("owner_name", name)
        owners.CreateFeature(f)
    f = wells = owners = ds = None

    aprx = tmp_path / "Survey.aprx"
    well_fields = [
        "well_name",
        "status",
        "owner",
        "water_depth_ft",
        "spud_date",
        "end_date",
        "notes",
    ]
    with zipfile.ZipFile(aprx, "w") as archive:
        archive.writestr(
            "Map/Map.json",
            json.dumps(
                {
                    "type": "CIMMap",
                    "name": "Map",
                    "layers": ["CIMPATH=Map/Wells.json"],
                    "standaloneTables": ["CIMPATH=Map/Owners.json"],
                }
            ),
        )
        archive.writestr("Map/Wells.json", json.dumps(_cim("Wells", "Wellbores", well_fields)))
        archive.writestr(
            "Map/Owners.json",
            json.dumps(_cim("Owners", "Owners", ["owner_code", "owner_name"], table=True)),
        )
    return aprx


@pytest.fixture
def ddb(tmp_path: Path) -> Path:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "survey.ddb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE sp_ref (wkid INTEGER, text VARCHAR)")
    con.execute("INSERT INTO sp_ref VALUES (4326, 'WGS 84')")
    con.execute(
        "CREATE TABLE Wells (OBJECTID INTEGER PRIMARY KEY, well_name VARCHAR, status VARCHAR, "
        "owner VARCHAR, water_depth_ft DOUBLE, spud_date TIMESTAMP, end_date TIMESTAMP, notes VARCHAR)"
    )
    con.execute(
        "INSERT INTO Wells VALUES (1, 'Alpha', 'ACTIVE', 'ACME', 110, '1990-01-02', '1991-01-01', NULL),"
        "(2, 'Beta', 'IDLE', 'BOLT', 70, NULL, NULL, NULL), (3, 'Gamma', 'IDLE', 'ACME', 80, NULL, NULL, NULL)"
    )
    con.execute(
        "CREATE TABLE Owners (OBJECTID INTEGER PRIMARY KEY, owner_code VARCHAR, owner_name VARCHAR)"
    )
    con.execute(
        "INSERT INTO Owners VALUES (1, 'ACME', 'Acme Drilling'), (2, 'BOLT', 'Bolt Energy')"
    )
    con.close()
    return path


# ---------------------------------------------------------------------------
# F1–F5: facts kept beside the prose
# ---------------------------------------------------------------------------
def test_the_hint_facts_say_what_the_prose_says() -> None:
    builder = catalog.CatalogBuilder()
    columns = [
        catalog.Column(name="n", alias="n", dtype="SmallInteger"),
        catalog.Column(name="u", alias="u", dtype="String"),
        catalog.Column(name="l", alias="l", dtype="String"),
        catalog.Column(name="m", alias="m", dtype="String"),
        catalog.Column(name="c", alias="c", dtype="String", keyval={"A": "a"}),
        catalog.Column(name="d", alias="d", dtype="Date"),
    ]
    counters = [
        catalog.Counter({"3": 1}),
        catalog.Counter({"NO": 1}),
        catalog.Counter({"no": 1}),
        catalog.Counter({"Mixed Case": 1}),
        catalog.Counter({"A": 1}),
        catalog.Counter({"2020-01-01": 1}),
    ]

    builder._add_values_hints(columns, counters)

    n, u, low, mixed, coded, date = columns
    assert (n.cast, n.match, n.example) == ("SMALLINT", "exact", "3")
    assert f"CAST AS {n.cast}" in n.hints[0] and f"cast({n.example} as SMALLINT)" in n.hints[1]
    assert (u.match, u.example) == ("upper", "NO") and "uppercase" in u.hints[0]
    assert (low.match, low.example) == ("lower", "no") and "lowercase" in low.hints[0]
    assert (mixed.match, mixed.example) == ("like", "Mixed") and "'%Mixed%'" in mixed.hints[1]
    assert coded.match == "exact" and "NEVER use SQL LIKE" in coded.hints[0]
    assert date.match is None and date.hints == []


def test_the_reader_keeps_source_facts_and_unsampled_columns(project: Path) -> None:
    full = layers_from_aprx.build_layers(project)
    pruned = [layer.prune_columns() for layer in full]

    wells = full[0]
    assert (wells.srid, wells.has_z, wells.oid, wells.count) == (4326, False, "OBJECTID", 2)
    assert wells.extent == [0.0, 1.0, 1.0, 2.0]
    assert "notes" in [c.name for c in wells.columns]  # F5: kept, not sampled
    assert "notes" not in [c.name for c in pruned[0].columns]
    assert pruned[0].srid == 4326  # pruning keeps the facts
    assert full[1].stype == "Table" and full[1].srid is None and full[1].count == 2


# ---------------------------------------------------------------------------
# O1–O4: the model and its view
# ---------------------------------------------------------------------------
def test_the_model_is_valid_and_its_view_is_layers_json(project: Path, tmp_path: Path) -> None:
    assert layers_from_aprx.main([str(project), "-o", str(tmp_path / "lj")]) == 0
    assert ossie.main([str(project), "-o", str(tmp_path / "m")]) == 0

    model = json.loads((tmp_path / "m/Survey.ossie.json").read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(ossie.geo_schema()).iter_errors(model)) == []
    assert ossie.check(model) == []
    view = json.dumps(ossie.model_to_layers(model), indent=2, ensure_ascii=False)
    assert view == (tmp_path / "lj/Layers.json").read_text(encoding="utf-8")
    # ... and the view equals the direct serialization Layers.pyt still writes
    pruned = [layer.prune_columns() for layer in layers_from_aprx.build_layers(project)]
    assert view == catalog.Layers(layers=[la for la in pruned if la.has_columns]).dumps()

    wells = model["datasets"][0]
    assert wells["primary_key"] == ["OBJECTID"]
    geometry = next(f for f in wells["fields"] if f["datatype"] == "Geometry")
    assert geometry["dimension"]["spatial"] == {"type": "point", "multi": False, "srid": 4326}
    notes = next(f for f in wells["fields"] if f["name"] == "notes")
    assert ossie._ext(notes, ossie.ESRI) == {"view": False, "sampled": False}
    status = next(f for f in wells["fields"] if f["name"] == "status")
    assert status["ai_context"]["match"] == "upper"
    assert ossie._ext(wells, ossie.ESRI)["count"] == 2


def test_the_ddb_supplies_srid_keys_and_observed_facts(project: Path, ddb: Path) -> None:
    layers = layers_from_aprx.build_layers(project)
    model = ossie.build_model(layers, name="Survey", source="survey.main", ddb=ddb)

    assert ossie.validate(model) == []
    wells = model["datasets"][0]
    assert wells["source"] == "survey.main.Wells"
    assert ossie._ext(wells, ossie.GEO) == {"row_count": 3}  # no geometry column, no extent
    fields = {f["name"]: f for f in wells["fields"]}
    status = ossie._ext(fields["status"], ossie.GEO)["stats"]
    assert status["value_counts"] == [["IDLE", 2], ["ACTIVE", 1]]
    depth = ossie._ext(fields["water_depth_ft"], ossie.GEO)["stats"]
    assert (depth["min"], depth["max"], depth["nulls"]) == (70.0, 110.0, 0)
    spud = ossie._ext(fields["spud_date"], ossie.GEO)["stats"]
    assert spud["min"].startswith("1990-01-02") and spud["nulls"] == 2


def test_facts_recorded_at_export_are_read_while_the_row_count_holds(
    project: Path, ddb: Path
) -> None:
    duckdb = pytest.importorskip("duckdb")
    from layers_json import duckdb_export

    layers = layers_from_aprx.build_layers(project)
    computed = ossie.build_model(layers, name="Survey", source="survey.main", ddb=ddb)
    with duckdb.connect(str(ddb)) as con:
        for table in ("Wells", "Owners"):
            duckdb_export.write_facts(con, table, duckdb_export.table_facts(con, table))
    assert ossie.build_model(layers, name="Survey", source="survey.main", ddb=ddb) == computed

    with duckdb.connect(str(ddb)) as con:  # a recorded fact the data does not show...
        facts = duckdb_export.read_facts(con)["Wells"]
        facts["columns"]["status"]["approx_distinct"] = 99
        duckdb_export.write_facts(con, "Wells", facts)
    model = ossie.build_model(layers, name="Survey", ddb=ddb)
    status = next(f for f in model["datasets"][0]["fields"] if f["name"] == "status")
    assert (
        ossie._ext(status, ossie.GEO)["stats"]["approx_distinct"] == 99
    )  # ...is read, not recomputed

    with duckdb.connect(str(ddb)) as con:  # once the table changes, the record is ignored
        con.execute("INSERT INTO Wells (OBJECTID, status) VALUES (4, 'IDLE')")
    model = ossie.build_model(layers, name="Survey", ddb=ddb)
    status = next(f for f in model["datasets"][0]["fields"] if f["name"] == "status")
    assert ossie._ext(status, ossie.GEO)["stats"]["approx_distinct"] == 2


def test_writers_warn_when_the_export_does_not_hold_the_map(
    project: Path, ddb: Path, tmp_path: Path, capsys
) -> None:
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(str(ddb)) as con:
        con.execute("DROP TABLE Owners")
    args = [str(project), "--ddb", str(ddb), "-o", str(tmp_path), "--json"]

    assert ossie.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    # The fixture's Wells table holds 3 rows; the map layer has 2 features.
    assert report["warnings"] == [
        "Wells: the map layer has 2 features but survey.main.Wells holds 3 rows; the export "
        "is out of date or was made without the layer's definition query",
        "Owners: survey.main.Owners is not in survey.ddb",
    ]
    assert okf.main([*args[:-3], "-o", str(tmp_path / "okf"), "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["warnings"]) == 2


def test_writers_warn_when_the_data_holds_values_its_codes_do_not_name() -> None:
    # NorthSea Wells.source: the domain says DECC, the data says OGA.
    def wells(value_counts, nulls=0):
        stats = {"approx_distinct": len(value_counts), "nulls": nulls, "value_counts": value_counts}
        field = ossie._with_ext(
            {"name": "source", "datatype": "String"},
            **{ossie.GEO: {"codes": [{"value": "DECC", "label": "UK"}, {"value": "NPD", "label": "Norway"}],
                           "stats": stats}},
        )  # fmt: skip
        return {
            "datasets": [
                ossie._with_ext(
                    {"name": "Wells", "source": "NorthSea.main.Wells", "fields": [field]},
                    **{ossie.ESRI: {"uri": "x.gdb/Wells"}, ossie.GEO: {"row_count": 7}},
                )
            ]
        }

    assert ossie.export_warnings(wells([["OGA", 5], ["NPD", 2]]), "NorthSea.ddb") == [
        "Wells.source: values with no code: OGA; codes with no rows: DECC. "
        "Hints built from the codes miss those rows"
    ]
    # Only the most frequent values were kept: a missing code may still have rows.
    assert ossie.export_warnings(wells([["OGA", 5]]), "NorthSea.ddb") == [
        "Wells.source: values with no code: OGA. Hints built from the codes miss those rows"
    ]
    assert ossie.export_warnings(wells([["NPD", 5]], nulls=2), "NorthSea.ddb") == []


def test_a_numeric_domain_matches_codes_by_value() -> None:
    # PODS PIPE_SEGMENT.outside_diameter: Real domain code 16 names the stored 16.0.
    def pipes(value_counts):
        stats = {"approx_distinct": len(value_counts), "nulls": 0, "value_counts": value_counts}
        field = ossie._with_ext(
            {"name": "outside_diameter", "datatype": "Float"},
            **{ossie.GEO: {"codes": [{"value": "16", "label": "16.000"}, {"value": "20", "label": "20.000"}],
                           "stats": stats}},
        )  # fmt: skip
        return {
            "datasets": [
                ossie._with_ext(
                    {"name": "PIPE SEGMENT", "source": "PODS.main.PIPE_SEGMENT", "fields": [field]},
                    **{ossie.ESRI: {"uri": "x.gdb/PIPE_SEGMENT"}, ossie.GEO: {"row_count": 3}},
                )
            ]
        }

    assert ossie.export_warnings(pipes([[16.0, 3]]), "PODS.ddb") == []
    assert ossie.export_warnings(pipes([["16.0", 2], ["12.75", 1]]), "PODS.ddb") == [
        "PIPE SEGMENT.outside_diameter: values with no code: 12.75; codes with no rows: 20. "
        "Hints built from the codes miss those rows"
    ]


def test_an_overlay_dataset_declares_its_spatial_index(project: Path, tmp_path: Path) -> None:
    cells = {
        "name": "cells",
        "source": "survey.main.cells",
        "fields": [{"name": "h3", "expression": {"sql": "h3"},
                    "datatype": "Integer"}],
        "spatial_index": {"type": "h3", "field": "h3", "resolution": 9},
    }  # fmt: skip
    layers = layers_from_aprx.build_layers(project)
    model = ossie.build_model(layers, name="Survey", authored={"datasets": [cells]})

    assert ossie.validate(model) == []
    ds = model["datasets"][-1]
    assert "spatial_index" not in ds
    assert ossie._ext(ds, ossie.GEO) == {"spatial_index": cells["spatial_index"]}
    files, _, _ = okf.render(model, tmp_path, aprx=project)
    assert "H3 resolution 9 spatial index on `h3`" in files[tmp_path / "datasets/cells.md"]


PROJECTS = Path(os.environ.get("ARCGIS_PROJECTS", "~/Documents/ArcGIS/Projects")).expanduser()


@pytest.mark.parametrize(
    "path", sorted(PROJECTS.glob("*/Layers.json")), ids=lambda p: p.parent.name
)
def test_every_local_catalog_round_trips(path: Path) -> None:
    """The prototype's 10-catalog check: each Layers.json on this machine is a view of its model."""
    text = path.read_text(encoding="utf-8")
    doc = json.loads(text)
    for layer in doc["layers"]:  # older writers omitted empty minmax/keyval
        for column in layer["columns"]:
            column.setdefault("minmax", [])
            column.setdefault("keyval", {})
    model = ossie.layers_to_model(doc, path.parent.name, f"{path.parent.name}.main")
    assert ossie.validate(model) == []
    view = ossie.model_to_layers(model)
    assert view == doc
    if text == json.dumps(doc, indent=2, ensure_ascii=False):  # the current writer's bytes
        assert json.dumps(view, indent=2, ensure_ascii=False) == text


# ---------------------------------------------------------------------------
# The prototype's negative cases: the schema or check refuses each
# ---------------------------------------------------------------------------
def tiny() -> dict:
    col = {"utype": None, "minmax": [], "keyval": {}, "hints": [], "values": []}
    return {
        "layers": [
            {"name": "A", "table_name": "A", "alias": "a", "stype": "Point", "display": "k",
             "subtype": None, "hints": [], "uri": "/x.gdb/A",
             "columns": [col | {"name": "t0", "alias": "", "dtype": "Date"},
                         col | {"name": "t1", "alias": "", "dtype": "Date"},
                         col | {"name": "k", "alias": "kind", "dtype": "SmallInteger", "utype": "m",
                                "minmax": [0, 9], "keyval": {"1": "one"}}]},
            {"name": "B", "alias": "b", "stype": "Polygon", "display": None, "subtype": None,
             "columns": [col | {"name": "s", "alias": "s", "dtype": "Single"}], "hints": [],
             "uri": "https://s/0"},
        ]
    }  # fmt: skip


def tiny_model() -> dict:
    rel = [
        {"name": "a_in_b", "from": "A", "to": "B",
         "spatial": {"from_field": "geometry", "to_field": "geometry", "predicate": "within"}},
        {"name": "a_during_a", "from": "A", "to": "A", "temporal": {"predicate": "during"}},
    ]  # fmt: skip
    return ossie.layers_to_model(
        tiny(), "tiny", "db.main", 4326, {"A": {"start": "t0", "end": "t1"}}, rel
    )


def _ds(m, name):
    return next(d for d in m["datasets"] if d["name"] == name)


def _field(m, ds, name):
    return next(f for f in _ds(m, ds)["fields"] if f["name"] == name)


def _set_geo(m, data):
    entry = next(
        e for e in _field(m, "A", "k")["nonportable_extensions"] if e["vendor_name"] == ossie.GEO
    )
    entry["data"] = data


def _rel(m, i):
    return m["relationships"][i]


NEGATIVE = {
    "no key and no predicate": ("schema", lambda m: m["relationships"].append({"name": "r", "from": "A", "to": "B"})),
    "half a foreign key": ("schema", lambda m: m["relationships"].append({"name": "r", "from": "A", "to": "B", "from_columns": ["k"]})),
    "unknown spatial predicate": ("schema", lambda m: _rel(m, 0)["spatial"].update(predicate="near")),
    "predicate and relate": ("schema", lambda m: _rel(m, 0)["spatial"].update(relate="T*F**F***")),
    "within_distance without distance": ("schema", lambda m: _rel(m, 0)["spatial"].update(predicate="within_distance")),
    "within_time without duration": ("schema", lambda m: _rel(m, 1)["temporal"].update(predicate="within_time")),
    "bad DE-9IM pattern": ("schema", lambda m: _rel(m, 0).update(spatial={"from_field": "geometry", "to_field": "geometry", "relate": "TTX"})),
    "half a valid time": ("schema", lambda m: _ds(m, "A").update(valid_time={"start": "t0"})),
    "an instant with an included end": ("schema", lambda m: _ds(m, "A").update(valid_time={"instant": "t0", "end_inclusive": True})),
    "end_inclusive that is not a flag": ("schema", lambda m: _ds(m, "A")["valid_time"].update(end_inclusive="yes")),
    "spatial type outside the vocabulary": ("schema", lambda m: _field(m, "B", "geometry")["dimension"]["spatial"].update(type="raster")),
    "spatial on a non-geometry field": ("check", lambda m: _rel(m, 0)["spatial"].update(from_field="k")),
    "relation to an unknown dataset": ("check", lambda m: _rel(m, 0).update(to="Z")),
    "key column that is not a field": ("check", lambda m: m["relationships"].append({"name": "r", "from": "A", "to": "B", "from_columns": ["kk"], "to_columns": ["s"]})),
    "temporal without valid time": ("check", lambda m: _rel(m, 1).update(to="B")),
    "valid time on a non-temporal field": ("check", lambda m: _ds(m, "A").update(valid_time={"instant": "k"})),
    "geometry without a spatial descriptor": ("check", lambda m: _field(m, "B", "geometry").pop("dimension")),
    "spatial descriptor on a string": ("check", lambda m: _field(m, "B", "s").update(dimension={"spatial": {"type": "point"}})),
    "profile code without label": ("check", lambda m: _set_geo(m, {"codes": [{"value": "1"}]})),
    "profile unknown key": ("check", lambda m: _set_geo(m, {"colour": "red"})),
    "primary key that is not a field": ("check", lambda m: _ds(m, "A").update(primary_key=["nope"])),
    "a metric with the name of a field": ("check", lambda m: _ds(m, "A").update(metrics=[{"name": "k", "expression": {"sql": "COUNT(*)"}}])),
    "dataset profile with a bad extent": ("check", lambda m: ossie._set_ext(_ds(m, "A"), ossie.GEO, extent=[1, 2])),
    "another profile name": ("check", lambda m: ossie._set_ext(m, ossie.GEO, profile="geo")),
    "spatial index on no field": ("check", lambda m: ossie._set_ext(_ds(m, "B"), ossie.GEO, spatial_index={"type": "h3", "field": "h"})),
    "spatial index of an unknown grid": ("check", lambda m: ossie._set_ext(_ds(m, "B"), ossie.GEO, spatial_index={"type": "hex", "field": "s"})),
}  # fmt: skip


def test_the_tiny_model_is_valid_and_round_trips() -> None:
    model = tiny_model()
    assert ossie._ext(model, ossie.GEO) == {"profile": "ossie-geo", "version": "0.1.0"}
    assert ossie.validate(model) == []
    view = ossie.model_to_layers(model)
    assert view["layers"][0].pop("temporal") == {"start": "t0", "end": "t1"}
    assert view == tiny()


def test_a_model_of_another_ossie_version_is_refused() -> None:
    """A 0.2 model keeps the view flags in ``custom_extensions``; reading it would show hidden fields."""
    with pytest.raises(ValueError, match="0.2.0.dev0"):
        ossie.model_to_layers(tiny_model() | {"version": "0.2.0.dev0"})


def test_layers_json_leaves_out_a_valid_time_on_a_field_it_does_not_carry() -> None:
    # An overlay computed field (CAST(text AS DATE)) is in the model, not in Layers.json.
    model = tiny_model()
    t0 = next(f for f in _ds(model, "A")["fields"] if f["name"] == "t0")
    ossie._set_ext(t0, ossie.ESRI, view=False)
    assert ossie.validate(model) == []
    assert "temporal" not in ossie.model_to_layers(model)["layers"][0]


def test_a_valid_time_can_include_its_end() -> None:
    """``end_inclusive`` is a flag beside the two fields: it passes the checks and reaches Layers.json."""
    valid = {"start": "t0", "end": "t1", "end_inclusive": True}
    model = ossie.layers_to_model(tiny(), "tiny", "db.main", 4326, {"A": valid}, [])
    assert ossie.validate(model) == []
    assert ossie.model_to_layers(model)["layers"][0]["temporal"] == valid


@pytest.mark.parametrize("case", NEGATIVE)
def test_negative(case) -> None:
    where, mutate = NEGATIVE[case]
    model = tiny_model()
    mutate(model)
    schema_errors = list(jsonschema.Draft202012Validator(ossie.geo_schema()).iter_errors(model))
    if where == "schema":
        assert schema_errors
    else:
        assert not schema_errors and ossie.check(model)


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------
def _write(path: Path, doc) -> Path:
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_the_overlay_reaches_every_writer(project: Path, tmp_path: Path) -> None:
    authored = _write(
        tmp_path / "layers.overlay.json",
        {
            "layers": {
                "Wells": {
                    "columns": {"water_depth_ft": {"unit": "ft", "alias": "water depth"}},
                    "valid_time": {"start": "spud_date", "end": "end_date"},
                    "fields": [
                        {"name": "spud_day", "expression": "CAST(spud_date AS DATE)", "datatype": "Date"}
                    ],
                    "derived_from": {"status": "copied from the regulator's register"},
                },
                "Owners": {"unique_keys": [["owner_code"]]},
            },
            "relationships": [
                {"name": "well_owner", "from": "Wells", "to": "Owners",
                 "from_columns": ["owner"], "to_columns": ["owner_code"]},
                {"name": "wells_near", "from": "Wells", "to": "Wells",
                 "spatial": {"from_field": "geometry", "to_field": "geometry",
                             "predicate": "within_distance", "distance": 500}},
            ],
        },
    )  # fmt: skip
    out = tmp_path / "out"
    assert layers_from_aprx.main([str(project), "-o", str(out), "--overlay", str(authored)]) == 0
    assert ossie.main([str(project), "-o", str(out), "--overlay", str(authored)]) == 0

    saved = json.loads((out / "Layers.json").read_text(encoding="utf-8"))
    depth = next(c for c in saved["layers"][0]["columns"] if c["name"] == "water_depth_ft")
    assert (depth["alias"], depth["utype"]) == ("water depth", "ft")
    model = json.loads((out / "Survey.ossie.json").read_text(encoding="utf-8"))
    assert ossie.validate(model) == []
    wells, owners = model["datasets"]
    assert wells["valid_time"] == {"start": "spud_date", "end": "end_date"}
    assert owners["unique_keys"] == [["owner_code"]]
    spud_day = next(f for f in wells["fields"] if f["name"] == "spud_day")
    assert ossie._ext(spud_day, ossie.ESRI) == {"view": False}
    assert [r["name"] for r in model["relationships"]] == ["well_owner", "wells_near"]
    # computed fields stay out of the view
    assert (
        json.loads(ossie.dumps(ossie.model_to_layers(model)))["layers"][0]["columns"]
        == saved["layers"][0]["columns"]
    )
    # Layers.json is the model's view, so the overlay's valid time reaches it too
    assert saved["layers"][0]["temporal"] == {"start": "spud_date", "end": "end_date"}

    # The OKF pages prune what Layers.json prunes, and keep the key and authored fields
    assert okf.main([str(project), "-o", str(out / "okf"), "--overlay", str(authored)]) == 0
    page = (out / "okf/datasets/Wells.md").read_text(encoding="utf-8")
    schema = page.split("# Schema", 1)[1].split("\n# ", 1)[0]
    assert "`notes`" not in page  # unsampled: not in Layers.json, not on the page
    assert "`spud_day`" in schema and "`OBJECTID`" in schema
    bundled = json.loads((out / "okf/Survey.ossie.json").read_text(encoding="utf-8"))
    assert "notes" in [f["name"] for f in bundled["datasets"][0]["fields"]]


def test_layers_json_refuses_an_overlay_the_model_rejects(project: Path, tmp_path: Path) -> None:
    authored = _write(
        tmp_path / "layers.overlay.json",
        {"layers": {"Wells": {"valid_time": {"start": "no_such_field", "end": "end_date"}}}},
    )
    out = tmp_path / "out"

    code = layers_from_aprx.main([str(project), "-o", str(out), "--overlay", str(authored)])

    assert code == 1  # validated like layers-ossie, so no bad `temporal` reaches Layers.json
    assert not (out / "Layers.json").exists()


def test_geo_ontology_overlay_form_is_accepted(tmp_path: Path) -> None:
    path = _write(tmp_path / "Layers.overlay.json", {"Wells": {"water_depth": {"utype": "meters"}}})
    assert overlay.load(path) == {
        "layers": {"Wells": {"columns": {"water_depth": {"unit": "meters"}}}}
    }


@pytest.mark.parametrize(
    ("doc", "message"),
    [
        ({"layers": {"Wells": {"colour": 1}}}, "unknown keys"),
        ({"layers": {"Wells": {"columns": {"x": {"utype": "m"}}}}}, "unknown keys"),
        ({"relationships": {}}, "must be a list"),
        ({"layers": {"Wells": {"columns": {"x": {"hints": "one"}}}}}, "list of strings"),
    ],
)
def test_a_malformed_overlay_is_refused(tmp_path: Path, doc, message) -> None:
    with pytest.raises(ValueError, match=message):
        overlay.load(_write(tmp_path / "o.json", doc))


def test_names_the_catalog_lacks_are_errors_and_the_writer_refuses(
    project: Path, tmp_path: Path, capsys
) -> None:
    for doc, message in (
        ({"layers": {"Nope": {}}}, "no layer named 'Nope'"),
        ({"layers": {"Wells": {"columns": {"nope": {"unit": "m"}}}}}, "has no column 'nope'"),
        ({"relationships": [{"name": "r", "from": "Wells", "to": "Owners", "from_columns": ["owner"],
                             "to_columns": ["nope"]}]}, "not fields of Owners"),
    ):  # fmt: skip
        path = _write(tmp_path / "o.json", doc)
        assert ossie.main([str(project), "-o", str(tmp_path / "m"), "--overlay", str(path)]) == 1
        assert message in capsys.readouterr().err
    assert not (tmp_path / "m/Survey.ossie.json").exists()


# ---------------------------------------------------------------------------
# suggest
# ---------------------------------------------------------------------------
def test_suggest_from_the_schema() -> None:
    col = catalog.Column
    layer = catalog.Layer(
        name="Leases",
        table_name="Leases",
        uri="x",
        alias="leases",
        stype="Polygon",
        columns=[
            col(name="effective_date", alias="", dtype="String", values=["2020-01-01"]),
            col(name="expiration_date_current", alias="", dtype="String", values=["2021-01-01"]),
            col(name="area_acres", alias="", dtype="Double"),
            col(name="depth", alias="", dtype="Double"),
            col(name="depth_uom", alias="", dtype="String", values=["ft"]),
        ],
    )

    found = overlay.suggest([layer])

    by_kind = {}
    for s in found:
        by_kind.setdefault(s["kind"], []).append(s)
    assert [s["value"]["name"] for s in by_kind["field"]] == [
        "effective_date_as_date",
        "expiration_date_current_as_date",
    ]
    assert by_kind["valid_time"][0]["value"] == {
        "start": "effective_date_as_date",
        "end": "expiration_date_current_as_date",
    }
    assert {s["path"][3]: s["value"] for s in by_kind["unit"]} == {
        "area_acres": "acre",
        "depth": "ft",
    }


def test_suggest_from_the_data(project: Path, ddb: Path, tmp_path: Path) -> None:
    code = layers_from_aprx.main(
        ["suggest", str(project), "--ddb", str(ddb), "-o", str(tmp_path), "--json"]
    )
    assert code == 0
    found = json.loads((tmp_path / overlay.SUGGESTED).read_text(encoding="utf-8"))
    keys = [s for s in found if s["kind"] == "unique_key"]
    assert {(s["path"][1], s["value"][0]) for s in keys} >= {
        ("Owners", "owner_code"),
        ("Wells", "well_name"),
    }
    rel = next(s for s in found if s["kind"] == "relationship")
    assert rel["value"] == {
        "name": "Wells_owner_Owners",
        "from": "Wells",
        "to": "Owners",
        "from_columns": ["owner"],
        "to_columns": ["owner_code"],
    }
    assert "3 of 3 non-null rows (100.0%)" in rel["evidence"]
    assert any(s["kind"] == "valid_time" for s in found)
    assert any(s["kind"] == "unit" and s["value"] == "ft" for s in found)


# ---------------------------------------------------------------------------
# A1–A4: inspect, --json, exit codes, --check
# ---------------------------------------------------------------------------
def test_inspect_lists_maps_and_layers_as_json(project: Path, capsys) -> None:
    assert layers_from_aprx.main(["inspect", str(project)]) == 0
    report = json.loads(capsys.readouterr().out)
    (only,) = report["maps"]
    assert only["name"] == "Map"
    assert [(r["name"], r["table"], r["kind"]) for r in only["layers"]] == [
        ("Wells", False, "filegdb"),
        ("Owners", True, "filegdb"),
    ]


def test_check_reports_staleness_and_json_reports_files(
    project: Path, tmp_path: Path, capsys
) -> None:
    out = tmp_path / "out"
    args = [str(project), "-o", str(out)]
    assert layers_from_aprx.main([*args, "--check"]) == 1  # nothing written yet
    assert not out.exists()
    capsys.readouterr()

    assert layers_from_aprx.main([*args, "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["written"] == [str(out / "Layers.json")]
    assert report["counts"] == {"layers": 2, "columns": 8}
    assert report["exit"] == 0

    assert layers_from_aprx.main([*args, "--check", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stale"] == []
    (out / "Layers.json").write_text("{}", encoding="utf-8")
    assert layers_from_aprx.main([*args, "--check"]) == 1


def test_an_empty_selection_exits_3(project: Path, tmp_path: Path, capsys) -> None:
    code = layers_from_aprx.main([str(project), "-o", str(tmp_path), "--include", "Nope", "--json"])
    assert code == layers_from_aprx.EXIT_EMPTY
    assert json.loads(capsys.readouterr().out)["exit"] == 3


def test_the_okf_bundle_is_current_after_writing_it(project: Path, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    assert okf.main([str(project), "-o", str(bundle)]) == 0
    assert okf.main([str(project), "-o", str(bundle), "--check"]) == 0
    (bundle / "datasets/Wells.md").write_text("edited", encoding="utf-8")
    assert okf.main([str(project), "-o", str(bundle), "--check"]) == 1


# ---------------------------------------------------------------------------
# A5, A6, O5: search, MCP, Layers.load
# ---------------------------------------------------------------------------
def test_search_reads_layers_json_a_model_and_a_bundle(
    project: Path, ddb: Path, tmp_path: Path
) -> None:
    assert layers_from_aprx.main([str(project), "-o", str(tmp_path / "lj")]) == 0
    assert ossie.main([str(project), "-o", str(tmp_path / "m"), "--ddb", str(ddb)]) == 0
    assert okf.main([str(project), "-o", str(tmp_path / "b")]) == 0

    for path in (tmp_path / "lj/Layers.json", tmp_path / "m/Survey.ossie.json", tmp_path / "b"):
        catalog_, model = search.load(path)
        assert catalog_.search("owner code")["matches"][0]["name"] == "Owners"
        assert catalog_.get_layer("wells")["name"] == "Wells"
        assert (model is None) == (path.name == "Layers.json")
    catalog_, _ = search.load(tmp_path / "m/Survey.ossie.json")
    wells = catalog_.get_layer("Wells")
    assert (wells["row_count"], wells["qualified_name"]) == (3, "survey.main.Wells")


def test_layers_load_reads_the_model_as_its_view(project: Path, tmp_path: Path) -> None:
    layers_model = pytest.importorskip("layers_json.layers")
    assert layers_from_aprx.main([str(project), "-o", str(tmp_path)]) == 0
    assert ossie.main([str(project), "-o", str(tmp_path)]) == 0

    from_json = layers_model.Layers.load(str(tmp_path / "Layers.json"))
    from_model = layers_model.Layers.load(str(tmp_path / "Survey.ossie.json"))
    assert from_model == from_json


def test_the_mcp_server_answers_over_its_tools(project: Path, tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from layers_json import mcp_server

    assert ossie.main([str(project), "-o", str(tmp_path)]) == 0
    server = mcp_server.build_server(tmp_path / "Survey.ossie.json")

    tools = {t.name for t in asyncio.run(server.list_tools())}
    assert tools == {"layer_search", "layer_get", "describe"}
    result = asyncio.run(server.call_tool("describe", {"dataset": "wells"}))
    assert json.loads(result.content[0].text)["dataset"]["name"] == "Wells"
    found = asyncio.run(server.call_tool("layer_search", {"query": "owner code"}))
    assert json.loads(found.content[0].text)["matches"][0]["name"] == "Owners"


def test_the_model_is_readable_as_yaml_whatever_the_data_holds() -> None:
    yaml = pytest.importorskip("yaml")
    model = tiny_model()
    # Some sources store UTF-8 addresses decoded as Latin-1: "Krč" arrives as "KrÄ\x8d".
    model["datasets"][0]["fields"][0]["ai_context"] = {"sample_values": ["KrÄ\x8d", "a\x7fb"]}

    text = ossie.dumps(model)

    assert "\\u008d" in text and "\\u007f" in text and "Ä" in text
    assert yaml.safe_load(text) == json.loads(text) == model


def test_timestamptz_facts_are_utc_whatever_the_session_time_zone() -> None:
    duckdb = pytest.importorskip("duckdb")
    from layers_json.duckdb_export import table_facts

    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t AS SELECT * FROM (VALUES (TIMESTAMPTZ '2024-01-29 14:16:27+00'), "
        "(TIMESTAMPTZ 'infinity'), (TIMESTAMPTZ '-infinity')) v(ts)"
    )
    seen = set()
    for zone in ("UTC", "Europe/Paris", "America/New_York"):
        con.execute(f"SET TimeZone = '{zone}'")
        seen.add(json.dumps(table_facts(con, "t", spatial=False), sort_keys=True, default=str))
    assert len(seen) == 1
    facts = json.loads(seen.pop())["columns"]["ts"]
    assert (facts["min"], facts["max"]) == ("-infinity", "infinity")
    assert sorted(v for v, _ in facts["value_counts"]) == [
        "-infinity",
        "2024-01-29 14:16:27+00",
        "infinity",
    ]
