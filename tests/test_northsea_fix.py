"""examples/northsea/fix_oilgas_source_domain.py against a stand-in arcpy (no ArcGIS here)."""

from __future__ import annotations

import importlib.util
import sys
import types
from collections import Counter
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples/northsea/fix_oilgas_source_domain.py"
CODES = {
    "NPD": "Norwegian Petroleum Directorate",
    "DECC": "Department of Energy & Climate Change",
    "DEA": "Danish Energy Agency",
    "NLOG": "NL Oil and GAS Portal",
}
# NorthSea.gdb, counted on 2026-11-12
ROWS = {
    "Wellbores": ["NPD"] * 3 + ["NLOG"] * 2 + ["DEA/GEUS"] * 2 + ["OGA"] * 4 + ["DEA", None],
    "Discoveries": ["NPD", "OGA", "NLOG", "DEA"],
}


@pytest.fixture
def fix():
    spec = importlib.util.spec_from_file_location("fix_oilgas_source_domain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_arcpy(gdb: str, codes: dict[str, str], calls: list) -> types.ModuleType:
    arcpy = types.ModuleType("arcpy")
    domain = types.SimpleNamespace(name="OILGAS_SOURCE", domainType="CodedValue", codedValues=codes)
    field = types.SimpleNamespace(name="source", domain="OILGAS_SOURCE")

    class Cursor:
        def __init__(self, path, _fields):
            self.rows = [(v,) for v in ROWS[Path(path).name]]

        def __enter__(self):
            return iter(self.rows)

        def __exit__(self, *_):
            return False

    def add(_gdb, _name, code, label):
        calls.append(("add", code, label))
        codes[code] = label

    def delete(_gdb, _name, code):
        calls.append(("delete", code))
        codes.pop(code)

    arcpy.Exists = lambda path: path == gdb
    arcpy.ListFields = lambda _path: [field]
    arcpy.da = types.SimpleNamespace(
        Walk=lambda path, datatype: [(path, [], list(ROWS))],
        ListDomains=lambda _path: [domain],
        SearchCursor=Cursor,
    )
    arcpy.management = types.SimpleNamespace(
        AddCodedValueToDomain=add,
        DeleteCodedValueFromDomain=delete,
        Copy=lambda src, dst: calls.append(("copy", Path(dst).name.startswith("NorthSea_backup_"))),
    )
    return arcpy


def test_plan_adds_the_missing_codes_and_removes_the_unused_one(fix) -> None:
    used = Counter({"NPD": 2751, "NLOG": 2449, "OGA": 5453, "DEA": 38, "DEA/GEUS": 292})
    add, remove, unknown = fix.plan(CODES, used)
    assert add == {"DEA/GEUS": fix.LABELS["DEA/GEUS"], "OGA": "Oil and Gas Authority"}
    assert remove == ["DECC"] and unknown == []
    assert fix.plan(CODES, used, keep_unused=True)[1] == []
    assert fix.plan(CODES, used + Counter({"NSTA": 1}))[2] == ["NSTA"]


def test_report_only_changes_nothing(fix, monkeypatch, tmp_path: Path, capsys) -> None:
    gdb, calls = str((tmp_path / "NorthSea.gdb").resolve()), []
    monkeypatch.setitem(sys.modules, "arcpy", fake_arcpy(gdb, dict(CODES), calls))
    assert fix.main([gdb]) == 0
    assert calls == [] and "run again with --apply" in capsys.readouterr().out


def test_apply_backs_up_then_fixes_the_domain(fix, monkeypatch, tmp_path: Path) -> None:
    gdb, calls, codes = str((tmp_path / "NorthSea.gdb").resolve()), [], dict(CODES)
    monkeypatch.setitem(sys.modules, "arcpy", fake_arcpy(gdb, codes, calls))
    assert fix.main([gdb, "--apply"]) == 0
    assert calls[0] == ("copy", True)
    assert [c[:2] for c in calls[1:]] == [("add", "DEA/GEUS"), ("add", "OGA"), ("delete", "DECC")]
    assert sorted(codes) == ["DEA", "DEA/GEUS", "NLOG", "NPD", "OGA"]
    assert fix.main([gdb, "--apply"]) == 0  # a second run has nothing to change
    assert len(calls) == 4
