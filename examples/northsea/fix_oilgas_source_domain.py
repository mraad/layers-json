"""Fix the OILGAS_SOURCE coded-value domain in NorthSea.gdb (ArcGIS Pro, Windows).

The domain is older than the data. The rows of Wellbores.source and Discoveries.source
hold codes the domain does not have, and the domain has a code no row uses:

    OGA       4,975 Wellbores + 478 Discoveries   no code (UK DECC became the OGA in 2016)
    DEA/GEUS    292 Wellbores                     no code
    DECC          0 rows                          code with no rows

So the decoded values, and the query hints layers-json builds from them, miss those
rows. This script adds the missing codes and removes the unused ones. It changes the
domain only; no row changes.

Run it with the ArcGIS Pro Python (close the project in ArcGIS Pro first: a domain edit
needs a schema lock):

    "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\scripts\\propy.bat" fix_oilgas_source_domain.py C:\\data\\NorthSea\\NorthSea.gdb
    ... --apply                 make the changes (without it: report only)
    ... --apply --keep-unused   add the missing codes, keep DECC

With --apply it first copies the geodatabase to NorthSea_backup_<timestamp>.gdb beside
it (--no-backup skips that). Then run layers-json and layers-okf again: the warning
"values with no code" goes away. The DuckDB export holds codes, so it does not change.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from collections import Counter
from pathlib import Path

DOMAIN = "OILGAS_SOURCE"
# Labels for the codes the data uses and the domain lacks. A value not listed here
# stops the script: a person must choose its label.
LABELS = {
    "OGA": "Oil and Gas Authority",
    "DEA/GEUS": "Danish Energy Agency / Geological Survey of Denmark and Greenland",
}


def plan(codes: dict[str, str], used: Counter, keep_unused: bool = False):
    """``(add, remove, unknown)``: codes to add with labels, codes to remove, values with no label."""
    missing = sorted(v for v in used if v not in codes)
    add = {v: LABELS[v] for v in missing if v in LABELS}
    unknown = [v for v in missing if v not in LABELS]
    remove = [] if keep_unused else sorted(c for c in codes if not used[c])
    return add, remove, unknown


def domain_fields(arcpy, gdb: str) -> list[tuple[str, str]]:
    """``(table path, field name)`` for every field in ``gdb`` that uses ``DOMAIN``."""
    found = []
    for dirpath, _dirnames, names in arcpy.da.Walk(gdb, datatype=["FeatureClass", "Table"]):
        for name in names:
            path = os.path.join(dirpath, name)
            found += [(path, f.name) for f in arcpy.ListFields(path) if f.domain == DOMAIN]
    return found


def used_values(arcpy, fields: list[tuple[str, str]]) -> Counter:
    """How many rows hold each value, over every field that uses the domain."""
    used: Counter = Counter()
    for path, name in fields:
        with arcpy.da.SearchCursor(path, [name]) as rows:
            used.update(str(v).strip() for (v,) in rows if v is not None and str(v).strip())
    return used


def coded_values(arcpy, gdb: str) -> dict[str, str]:
    for domain in arcpy.da.ListDomains(gdb):
        if domain.name == DOMAIN:
            if domain.domainType != "CodedValue":
                raise SystemExit(f"{DOMAIN} is a {domain.domainType} domain, not CodedValue")
            return {str(k): v for k, v in domain.codedValues.items()}
    raise SystemExit(f"{gdb} has no domain named {DOMAIN}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("gdb", type=Path, help="path to NorthSea.gdb")
    parser.add_argument("--apply", action="store_true", help="change the domain")
    parser.add_argument("--keep-unused", action="store_true", help="do not remove unused codes")
    parser.add_argument("--no-backup", action="store_true", help="do not copy the gdb first")
    args = parser.parse_args(argv)

    import arcpy  # ArcGIS Pro only; imported here so plan() can be tested without it

    gdb = str(args.gdb.resolve())
    if not arcpy.Exists(gdb):
        print(f"error: {gdb} does not exist", file=sys.stderr)
        return 1
    fields = domain_fields(arcpy, gdb)
    used = used_values(arcpy, fields)
    codes = coded_values(arcpy, gdb)
    add, remove, unknown = plan(codes, used, args.keep_unused)

    print(f"{DOMAIN} is used by: " + ", ".join(f"{os.path.basename(p)}.{f}" for p, f in fields))
    print("rows per value: " + ", ".join(f"{v}={n:,}" for v, n in sorted(used.items())))
    print("codes now: " + ", ".join(f"{c}={label!r}" for c, label in sorted(codes.items())))
    for code, label in add.items():
        print(f"add code {code!r} = {label!r} ({used[code]:,} rows)")
    for code in remove:
        print(f"remove code {code!r} = {codes[code]!r} (0 rows)")
    if unknown:
        print(
            "error: these values have no code and no label in LABELS: "
            + ", ".join(repr(v) for v in unknown)
            + ". Add a label for each to LABELS, then run again.",
            file=sys.stderr,
        )
        return 1
    if not add and not remove:
        print("nothing to change: every value has a code and every code has rows.")
        return 0
    if not args.apply:
        print("report only: run again with --apply to make these changes.")
        return 0

    if not args.no_backup:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = str(args.gdb.resolve().with_name(f"{args.gdb.stem}_backup_{stamp}.gdb"))
        arcpy.management.Copy(gdb, backup)
        print(f"backup: {backup}")
    for code, label in add.items():
        arcpy.management.AddCodedValueToDomain(gdb, DOMAIN, code, label)
    for code in remove:
        arcpy.management.DeleteCodedValueFromDomain(gdb, DOMAIN, code)

    after = coded_values(arcpy, gdb)
    left, _remove, _unknown = plan(after, used, keep_unused=True)
    if left or any(c in after for c in remove):
        print(f"error: the domain is not as planned: {after}", file=sys.stderr)
        return 1
    print("done. codes now: " + ", ".join(f"{c}={label!r}" for c, label in sorted(after.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
