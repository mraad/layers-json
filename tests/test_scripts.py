"""The loaders live in bash heredocs ruff and pytest cannot see. ``bash -n`` is
the syntax check; the path-normalization cases are the ones that already bit.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LOADERS = ("fgdb_to_duckdb.sh", "fgdb_to_postgis.sh", "fgdb_to_oracle.sh")


@pytest.mark.parametrize("name", LOADERS)
def test_loader_is_valid_bash(name: str) -> None:
    subprocess.run(["bash", "-n", str(SCRIPTS / name)], check=True)


@pytest.mark.parametrize("name", LOADERS)
def test_trailing_slashes_do_not_land_inside_the_gdb(tmp_path: Path, name: str) -> None:
    # `dirname NorthSea.gdb/` is NorthSea.gdb itself, so Layers.json would
    # resolve inside the folder and PG_DB would stem to empty. The scripts
    # strip every trailing slash before either lookup.
    missing = tmp_path / "NorthSea.gdb"
    env = os.environ.copy()
    env.pop("LAYERS", None)
    env["ORA_PASSWORD"] = "x"
    env["LOG_DIR"] = str(tmp_path / "logs")
    result = subprocess.run(
        ["bash", str(SCRIPTS / name), str(missing) + "//"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode != 0
    text = result.stdout + result.stderr
    assert "GDB not found:" in text
    assert "NorthSea.gdb//" not in text
    assert str(missing) in text


def _bash4() -> str | None:
    for bash in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "/bin/bash", "/usr/bin/bash"):
        probe = (
            subprocess.run([bash, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True)
            if Path(bash).exists()
            else None
        )
        if probe and probe.stdout.strip().isdigit() and int(probe.stdout) >= 4:
            return bash
    return None


def test_duckdb_loader_survives_a_coded_value_with_a_slash(tmp_path: Path) -> None:
    # GDAL's `ogrinfo -json` nests code "DEA/GEUS" under "DEA" and segfaults when
    # "DEA" is also a code (NorthSea OILGAS_SOURCE). The loader must not use it.
    ogr = pytest.importorskip("osgeo.ogr")
    bash = _bash4()
    if bash is None:
        pytest.skip("needs bash 4+")
    gdb = tmp_path / "Slash.gdb"
    ds = ogr.GetDriverByName("OpenFileGDB").CreateDataSource(str(gdb))
    ds.AddFieldDomain(
        ogr.CreateCodedFieldDomain(
            "SRC", "", ogr.OFTString, ogr.OFSTNone, {"DEA": "a", "DEA/GEUS": "b"}
        )
    )
    layer = ds.CreateLayer("t", geom_type=ogr.wkbPoint)
    field = ogr.FieldDefn("source", ogr.OFTString)
    field.SetDomainName("SRC")
    layer.CreateField(field)
    ds = None
    env = os.environ.copy()
    env.pop("LAYERS", None)
    env.update(LOG_DIR=str(tmp_path / "logs"), DUCKDB_PATH=str(tmp_path / "out.ddb"))
    result = subprocess.run(
        [bash, str(SCRIPTS / "fgdb_to_duckdb.sh"), str(gdb)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "t: 0 rows" in result.stdout + result.stderr
