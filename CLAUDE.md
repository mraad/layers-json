# Project development guide

Read `README.md` for public usage and `scripts/README.md` for bulk-loader policies.

## Architecture

- `layers_json/catalog.py` owns the standard-library catalog models, atomic JSON
  writer, XML guard, settings, and query-hint transformations.
- `Layers.pyt` imports that module. `PrepareTool` extends `CatalogBuilder` with
  ArcPy reading and UI. Keep ArcPy imports out of the shared catalog module.
- `layers_from_aprx.py` reads CIM and GDAL and calls the same catalog code.
  `okf_from_aprx.py` reuses that reader and writes Markdown. Neither loads `.pyt`.
- `duckdb_export.py` owns Arrow types/conversion, identifier quoting, DuckDB
  batch writes/indexes, and the data facts (`table_facts`, `write_facts`/`read_facts`
  on `_layer_facts`). The Pro toolbox and `aprx_to_duckdb.py` both call it;
  `layers-duckdb` records facts at export and `ossie.ddb_facts` reads them first.
- `aprx_to_duckdb_gdal.py` (`layers-duckdb-gdal`) is the ArcPy-free exporter: it
  reads layers with `inspect_project`, names tables with `aprx_to_duckdb.table_name`,
  stages rows through `ogr2ogr` to GeoPackage (GDAL's Parquet writer fails on coded
  domains with nulls) and writes with the same `duckdb_export` helpers.
- `scripts/aprx_to_duckdb.py` is a wrapper for the installed `layers-duckdb` entry
  point. Do not duplicate the implementation in the wrapper.
- `hide_update.py` owns Hide/Update configuration, selection, field rules, and the
  field classification policy (`build_schema`: OID/shape/subtype stay visible;
  area/length/GlobalID and blob/GUID/raster/XML fields are hidden). Both
  `Layers.pyt` and `hide_update_aprx.py` pass raw names and types to it; neither
  calls the other. Keep ArcPy and GDAL out of the shared rule engine.
- `layers.py` is the optional Pydantic read model. CLI imports must not require it.
- `ossie.py` writes the Ossie model (`layers-ossie`) from `build_layers` (unpruned).
  One pipeline: `.aprx` -> model -> views. `layers-json` writes `model_to_layers(model)`,
  byte-identical to `catalog.Layers(pruned).dumps()` that `Layers.pyt` writes; `layers-okf` renders pages.
  Model facts with no Layers.json slot are marked `ARCGIS {"view": false}`; what pruning
  drops (unsampled columns, layers with none) is also `"sampled": false`, and the OKF
  pages leave out exactly that (`okf_from_aprx.pages_view`), keeping key and authored fields.
  `overlay.py` owns the authored overlay and `suggest`; `okf_from_aprx.py` renders
  the bundle from the model; `search.py` / `mcp_server.py` serve lookup. All stdlib
  except the lazily imported extras (duckdb for `--ddb`, jsonschema, pyyaml, mcp).
- Warnings go through `layers_from_aprx.warn`: printed at once, and listed in the
  `--json` report by `finish`. Don't print `warning:` lines directly.
- `tests/toolbox_support.py` loads adapters with ArcPy doubles for unit tests only.

## Preserve these behaviors

Catalog serialization includes empty values and preserves field order. Service
layers omit `table_name`. XML parsing rejects DTD and entity declarations and
raises `ValueError` for malformed input, so callers handle one exception type.
`CatalogBuilder.message` is the only progress hook; the CLI leaves it a no-op.
Readers use layer aliases from CIM, not just feature-class names. Reuse parsed
metadata and open each source once. Catalog columns without values are pruned from Layers.json and the OKF pages; the
Ossie model (and the bundle's `NAME.ossie.json`) keeps them. New reader facts go on `Column`/`Layer` attributes, never into `to_dict`.

The active-map DuckDB toolbox excludes hidden/system fields and uses strict table
names matching the catalog. The full-project exporter preserves attributes except `SKIP_FIELDS` (+ `--skip-fields`) and
suffixes name collisions; `_export_layers` records the mapping. Both use WKB,
explicit Arrow temporal types, primary keys, and spatial indexes. Keep these
scope policies in their adapters and the conversion logic shared.

The toolbox replaces each table in a transaction. The full-project exporter
stages a database beside its destination and publishes only on success. The
hide/update CLI similarly writes a new sibling `.aprx`; preserve the original.

Toolboxes ship inside `layers_json/toolboxes` and resolve their sibling package
from the checkout or wheel. Pro disables user-site packages; do not rely on a
`pip install --user` installation. ArcGIS names its hooks in camelCase; Ruff permits those names.
The `.pyt` formatter is excluded to avoid unrelated UI-code churn.

## Verification

```bash
uv sync --extra dev --extra fgdb --extra duckdb
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv build
```

`uv run --extra mcp python scripts/smoke_projects.py` runs every command on NorthSea,
ERGIS, Naperville, Ohio and PODS_FirstPipe_2026 (read-only; output in `smoke-out/`; needs the
`mcp` extra). `docs/overview.html` explains the pipeline and the skip and prune rules. `tests/conftest.py` loads
pyarrow before GDAL: the other order breaks DuckDB Arrow scans in one process.

See `docs/smoke-testing.md` for native Pro checks. ArcPy doubles do not prove
native Pro behavior. Use temporary outputs for data tests; do not overwrite
source projects or existing databases. See `scripts/CLAUDE.md` for loader invariants.
