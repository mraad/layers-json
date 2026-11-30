#!/usr/bin/env python3
"""Smoke-test the agentic commands on real ArcGIS Pro projects (read-only).

    uv run python scripts/smoke_projects.py [--projects DIR] [--out smoke-out] [NAME ...]

For NorthSea, ERGIS, Naperville, Ohio and PODS_FirstPipe_2026 (by default) it runs every command as an agent
would, in separate processes, writes everything under ``--out``, and records what it
found in ``--out/report.json``. Nothing in a project folder is written. The upstream
layers-json (``LAYERS_JSON_UPSTREAM``, default ``../layers-json-0.4.2/.venv/bin/layers-json``)
is the byte reference for Layers.json; Ossie's own validator (``OSSIE_HOME``, default
``../ossie``) checks the models against the extended schema.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from layers_json import duckdb_export, ossie, search
from layers_json.layers import Layers

HERE = Path(__file__).resolve().parent.parent
BIN = Path(sys.executable).parent
UPSTREAM = Path(
    os.environ.get("LAYERS_JSON_UPSTREAM", HERE.parent / "layers-json-0.4.2/.venv/bin/layers-json")
)
OSSIE_HOME = Path(os.environ.get("OSSIE_HOME", HERE.parent / "ossie"))
PROJECTS = {
    # name: (database, the overlay layer a reviewer verifies, search query -> expected first hit)
    "NorthSea": ("NorthSea.ddb", "Wells", ("oil wells", "Wells")),
    "ERGIS": ("ergis.ddb", "Competitor Leases", ("competitor leases", "Competitor Leases")),
    "Naperville": ("naperville.ddb", "MainBreaks", ("main breaks", "MainBreaks")),
    "Ohio": ("Ohio.duckdb", "Adams_Crashes", ("crashes", "Adams_Crashes")),
    "PODS_FirstPipe_2026": ("PODS_FirstPipe_2026.duckdb", "VALVE", ("valve", "VALVE")),
}
# What PROJECTS.md found by hand, which `suggest` should find from the data.
EXPECTED = {
    "NorthSea": [("valid_time", ["layers", "Wells", "valid_time"], {"start": "entry_date", "end": "completion_date"})],
    "ERGIS": [("field", ["layers", "Company Leases", "fields"], {"name": "effective_date_as_date"}),
              ("period", ["layers", "Competitor Leases", "periods", "effective_date..expiration_date_current"], None)],
    "Naperville": [("unique_key", ["layers", "Flow_Valve", "unique_keys"], None)],
    "Ohio": [("unique_key", ["layers", "Adams_Streets", "unique_keys"], None)],
    # PODS records are valid from from_date to to_date (the PODS model's own convention)
    "PODS_FirstPipe_2026": [("valid_time", ["layers", "VALVE", "valid_time"], {"start": "from_date", "end": "to_date"})],
}  # fmt: skip
VERIFIED = "verified:\n  - by: human:smoke-test\n    at: 2026-10-10T00:00:00Z"
COPY_BELOW = 50_000_000  # bytes: a .ddb this small is copied to test recorded facts end to end


def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)


def tool(name: str) -> Path:
    return BIN / name


def snapshot(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def matches(found: list[dict], kind: str, path: list, value: dict | None) -> dict | None:
    for s in found:
        if (
            s["kind"] == kind
            and s["path"] == path
            and (value is None or all(s["value"].get(k) == v for k, v in value.items()))
        ):
            return s
    return None


def mcp_round_trip(model_path: Path, query: str) -> str:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.types import TextContent

    async def go() -> str:
        params = StdioServerParameters(command=str(tool("layers-mcp")), args=[str(model_path)])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = sorted(t.name for t in (await session.list_tools()).tools)
            result = await session.call_tool("layer_search", {"query": query, "limit": 1})
            block = result.content[0]
            assert isinstance(block, TextContent), block
            first = json.loads(block.text)["matches"][0]["name"]
            return f"{tools} -> {first}"

    return asyncio.run(go())


def recorded_facts(ddb: Path, model: dict) -> dict:
    """A7 on the real data, without writing to the project's database: each table's
    facts are taken from the attached (read-only) export, recorded in a scratch
    database, read back, and compared with what `layers-ossie --ddb` computed."""
    import duckdb

    con = duckdb.connect()
    con.execute(f"ATTACH '{ddb}' AS src (READ_ONLY)")
    con.execute("LOAD spatial")
    tables = {
        t.casefold(): t
        for (t,) in con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_catalog = 'src' AND table_schema = 'main'"
        ).fetchall()
    }
    compared, differ = 0, []
    pending = []
    for ds in model["datasets"]:
        geo = ossie._ext(ds, ossie.GEO) or {}
        if "row_count" not in geo or not (ossie._ext(ds, ossie.ARCGIS) or {}).get("uri"):
            continue
        table = tables[ds["source"].rsplit(".", 1)[-1].casefold()]
        duckdb_export.write_facts(con, table, duckdb_export.table_facts(con, table, catalog="src"))
        pending.append((ds, geo, table))
    recorded = duckdb_export.read_facts(con)
    for ds, geo, table in pending:
        facts = recorded[table]
        stats = {k.casefold(): v for k, v in facts["columns"].items()}
        if facts["row_count"] != geo["row_count"] or facts.get("extent") != geo.get("extent"):
            differ.append(ds["name"])
        for f in ds["fields"]:
            if "stats" in (field := ossie._ext(f, ossie.GEO) or {}):
                compared += 1
                if stats.get(f["name"].casefold()) != field["stats"]:
                    differ.append(f"{ds['name']}.{f['name']}")
    con.close()
    return {"tables": len(pending), "fields": compared, "differ": differ}


def smoke(name: str, root: Path, out: Path) -> dict:
    ddb_name, reviewed, (query, expected_hit) = PROJECTS[name]
    project = root / name
    if not (project / f"{name}.aprx").exists():  # Naperville/Naperville/Naperville.aprx
        project /= name
    aprx, ddb = project / f"{name}.aprx", project / ddb_name
    overlay = HERE / "examples" / name.lower() / "layers.overlay.json"
    work = out / name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    r: dict = {"project": name}
    started = time.time()
    common = [aprx]
    model_args = ["--ddb", ddb]

    # A1: what would be read, without opening a GDB
    inspected = json.loads(run([tool("layers-json"), "inspect", aprx]).stdout)
    r["inspect_layers"] = sum(len(m["layers"]) for m in inspected["maps"])

    # F1–F5 changed nothing in Layers.json: byte-identical to the upstream reader
    up = run([UPSTREAM, *common, "-o", work / "upstream"])
    new = run([tool("layers-json"), *common, "-o", work / "catalog", "--json"])
    report = json.loads(new.stdout)
    r["layers_json"] = report["counts"]
    r["layers_json_identical_to_upstream"] = (
        up.returncode == 0
        and (work / "upstream/Layers.json").read_bytes()
        == (work / "catalog/Layers.json").read_bytes()
    )
    r["layers_json_check_exit"] = run(
        [tool("layers-json"), *common, "-o", work / "catalog", "--check"]
    ).returncode

    # O1–O4 without the overlay: the view is Layers.json, byte for byte
    plain = run([tool("layers-ossie"), *common, *model_args, "-o", work / "model-plain", "--json"])
    assert plain.returncode == 0, plain.stderr[-2000:]
    plain_model = json.loads((work / f"model-plain/{name}.ossie.json").read_text(encoding="utf-8"))
    view = json.dumps(ossie.model_to_layers(plain_model), indent=2, ensure_ascii=False)
    r["model_view_equals_layers_json"] = view == (work / "catalog/Layers.json").read_text(
        encoding="utf-8"
    )

    # ... and with it: valid against the extended schema, check, and Ossie's own validator
    done = run(
        [
            tool("layers-ossie"),
            *common,
            *model_args,
            "--overlay",
            overlay,
            "-o",
            work / "model",
            "--json",
        ]
    )
    assert done.returncode == 0, done.stderr[-2000:]
    model_path = work / f"model/{name}.ossie.json"
    model = json.loads(model_path.read_text(encoding="utf-8"))
    r["model"] = json.loads(done.stdout)["counts"]
    r["model_errors"] = ossie.validate(model)
    upstream_validator = run(
        ["uv", "run", "--quiet", OSSIE_HOME / "validation/validate.py", model_path],
        env=os.environ | {"OSSIE_SCHEMA": str(HERE / "layers_json/schemas/ossie-geo-schema.json")},
    )
    r["ossie_validate_exit"] = upstream_validator.returncode
    r["ossie_validate_tail"] = (
        (upstream_validator.stdout + upstream_validator.stderr).strip().splitlines()[-3:]
    )
    r["profile"] = ossie._ext(model, ossie.GEO)
    r["layers_json_warnings"] = report.get("warnings", [])
    r["model_warnings"] = json.loads(done.stdout).get("warnings", [])

    datasets, srids, uri_srids, keys, mismatch, missing, hidden, z = (
        [],
        set(),
        {},
        {},
        {},
        [],
        0,
        [],
    )
    for ds in model["datasets"]:
        arcgis, geo = ossie._ext(ds, ossie.ARCGIS) or {}, ossie._ext(ds, ossie.GEO) or {}
        if arcgis.get("view") is False and "uri" not in arcgis:
            continue  # an overlay dataset
        datasets.append(ds["name"])
        for f in ds["fields"]:
            if f.get("datatype") == "Geometry":
                srids.add(f["dimension"]["spatial"].get("srid"))
            hidden += (ossie._ext(f, ossie.ARCGIS) or {}).get("view") is False
        uri_srids[str(arcgis.get("uri_srid"))] = uri_srids.get(str(arcgis.get("uri_srid")), 0) + 1
        keys[",".join(ds.get("primary_key") or [])] = (
            keys.get(",".join(ds.get("primary_key") or []), 0) + 1
        )
        if arcgis.get("has_z"):
            z.append(ds["name"])
        if "row_count" not in geo:
            missing.append(ds["name"])
        elif geo["row_count"] != arcgis.get("count"):
            mismatch[ds["name"]] = {"gdb": arcgis.get("count"), "ddb": geo["row_count"]}
    r["facts"] = {
        "geometry_srid_in_model": sorted(s for s in srids if s is not None),
        "gdb_srid_by_layers": uri_srids,
        "primary_keys": keys,
        "layers_with_z": len(z),
        "fields_not_in_layers_json": hidden,
        "gdb_vs_ddb_row_count_mismatch": mismatch,
        "layers_missing_from_ddb": missing,
        "relationships": len(model.get("relationships", [])),
        "valid_time": {
            ds["name"]: ds["valid_time"] for ds in model["datasets"] if "valid_time" in ds
        },
    }
    # The writers warn about exactly the layers the facts show the export does not hold;
    # domain warnings ("values with no code") are about field values, not row counts.
    held = [w for w in r["model_warnings"] if "values with no code" not in w]
    r["warnings_match_facts"] = sorted(w.split(":")[0] for w in held) == sorted(
        [*mismatch, *missing]
    )

    # A7: facts recorded at export equal the computed ones, on the real data
    r["recorded_facts"] = recorded_facts(ddb, model)
    if ddb.stat().st_size < COPY_BELOW:  # ... and a copy carrying them yields the same model
        copy = work / "ddb" / ddb.name
        copy.parent.mkdir()
        shutil.copy2(ddb, copy)
        import duckdb

        with duckdb.connect(str(copy)) as con:
            con.execute("LOAD spatial")
            for (table,) in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' "
                "AND table_name <> 'sp_ref'"
            ).fetchall():
                duckdb_export.write_facts(con, table, duckdb_export.table_facts(con, table))
        again = run([tool("layers-ossie"), *common, "--ddb", copy, "-o", work / "model-recorded"])
        r["recorded_facts_model_identical"] = again.returncode == 0 and (
            (work / f"model-recorded/{name}.ossie.json").read_bytes()
            == (work / f"model-plain/{name}.ossie.json").read_bytes()
        )

    # Overlay spatial_index: in the model, on the page, and true of the data (H3 index bits)
    indexed = {
        ds["name"]: (ds["source"], idx)
        for ds in model["datasets"]
        if (idx := (ossie._ext(ds, ossie.GEO) or {}).get("spatial_index"))
    }
    if indexed:
        import duckdb

        with duckdb.connect(str(ddb), read_only=True) as con:
            r["spatial_index"] = {
                n: idx
                | {
                    "resolutions_in_data": [
                        row[0]
                        for row in con.execute(
                            f"SELECT DISTINCT ({duckdb_export.quote(idx['field'])} >> 52) & 15 "
                            f"FROM {duckdb_export.quote(source.rsplit('.', 1)[-1])} ORDER BY 1"
                        ).fetchall()
                    ]
                }
                for n, (source, idx) in indexed.items()
                if idx["type"] == "h3"
            }

    # layers-hide-update --check with the project's own rules: reports, writes nothing
    listing = {p.name: p.stat().st_mtime_ns for p in project.iterdir()}
    if (project / "HideUpdateTool.json").is_file():
        hide = run([tool("layers-hide-update"), aprx, "--check", "--json"])
        hidden_report = json.loads(hide.stdout)
        r["hide_update_check"] = {
            "exit": hide.returncode,
            "stale": hidden_report.get("stale"),
            "counts": hidden_report.get("counts"),
        }
    else:  # no rules of its own: the command would exit 2 (usage)
        r["hide_update_check"] = "skipped: no HideUpdateTool.json"
    r["project_folder_unchanged"] = listing == {
        p.name: p.stat().st_mtime_ns for p in project.iterdir()
    }

    # K1–K6, A3, A4: bundle, rerun is byte-identical, --check, trust carry-forward
    bundle = work / "okf"
    okf_args = [
        tool("layers-okf"),
        *common,
        *model_args,
        "--overlay",
        overlay,
        "-o",
        bundle,
        "--fresh-days",
        "30",
    ]
    first = run([*okf_args, "--json"])
    assert first.returncode == 0, first.stderr[-2000:]
    r["okf_warnings"] = json.loads(first.stdout).get("warnings", [])
    before = snapshot(bundle)
    if indexed:
        pages = [(bundle / f"datasets/{n}.md").read_text(encoding="utf-8") for n in indexed]
        r["spatial_index_on_page"] = all("spatial index on" in p for p in pages)
    run(okf_args)
    r["okf_files"] = len(before)
    r["okf_rerun_identical"] = snapshot(bundle) == before
    r["okf_check_exit"] = run([*okf_args, "--check"]).returncode
    page = bundle / f"datasets/{reviewed.replace(' ', '_')}.md"
    text = page.read_text(encoding="utf-8")
    page.write_text(
        text.replace("definition_sha256:", f"{VERIFIED}\ndefinition_sha256:"), encoding="utf-8"
    )
    run(okf_args)
    r["okf_verified_kept_when_unchanged"] = VERIFIED in page.read_text(encoding="utf-8")
    without = [a for a in okf_args if a not in ("--overlay", overlay)]
    run(without)  # the reviewed layer's overlay entries are gone: its definition changed
    log = (bundle / "log.md").read_text(encoding="utf-8")
    r["okf_verified_dropped_when_changed"] = VERIFIED not in page.read_text(encoding="utf-8") and (
        "Its verification was dropped." in log
    )
    run(okf_args)  # leave the full bundle (overlay: relationships, keys) for consumers of smoke-out

    # suggest: rediscover what PROJECTS.md found by hand
    sug = run(
        [tool("layers-json"), "suggest", *common, "--ddb", ddb, "-o", work / "suggest", "--json"]
    )
    assert sug.returncode == 0, sug.stderr[-2000:]
    found = json.loads((work / "suggest/layers.overlay.suggested.json").read_text(encoding="utf-8"))
    r["suggest_counts"] = json.loads(sug.stdout)["counts"]
    r["suggest_expected"] = {}
    for kind, path, value in EXPECTED[name]:
        hit = matches(found, kind, path, value)
        label = "/".join(path[1:]) or f"{value['from']}.{value['from_columns'][0]}"  # type: ignore[index]
        r["suggest_expected"][f"{kind} {label}"] = hit["evidence"] if hit else None

    # A5, O5, A6: search, Layers.load, MCP
    catalog_, _ = search.load(bundle)
    first_hit = (catalog_.search(query)["matches"] or [{}])[0].get("name")
    r["search"] = {"query": query, "first": first_hit, "ok": first_hit == expected_hit}
    r["layers_load_model_equals_json"] = Layers.load(
        str(work / f"model-plain/{name}.ossie.json")
    ) == Layers.load(str(work / "catalog/Layers.json"))
    if name == "NorthSea":
        r["mcp"] = mcp_round_trip(model_path, query)
    r["seconds"] = round(time.time() - started, 1)
    return r


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("names", nargs="*", default=list(PROJECTS))
    parser.add_argument(
        "--projects", type=Path, default=Path("~/Documents/ArcGIS/Projects").expanduser()
    )
    parser.add_argument("--out", type=Path, default=HERE / "smoke-out")
    args = parser.parse_args()
    results = []
    for name in args.names:
        print(f"== {name}", file=sys.stderr, flush=True)
        results.append(smoke(name, args.projects, args.out))
        print(json.dumps(results[-1], indent=2, ensure_ascii=False), flush=True)
    (args.out / "report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
