#!/usr/bin/env python3
"""Author an **OKF v0.3 knowledge bundle** from an ``.aprx`` + File GDB (or PostGIS).

Same reading as ``layers-json`` and the same model as ``layers-ossie``: the bundle
carries ``NAME.ossie.json`` at its root as the normative file, and every page is a
view of one of its datasets. This is the form geo-ontology's ``make_okf.py`` writes,
so its ontology, rules and actions can join the same bundle::

    layers-okf <project.aprx> -o <bundle-dir> [--ddb X.ddb] [--overlay F] [--fresh-days N]

Output::

    <bundle-dir>/
      index.md                    # okf_version: "0.3", one entry per dataset
      NAME.ossie.json             # the Apache Ossie semantic model
      datasets/<Table>.md         # type: Ossie Dataset
      log.md                      # OKF §9: what each run created, changed or dropped
      references/skills/layers-json/SKILL.md

Trust (``verified``, ``status``, ``stale_after``) is the one thing a person edits in
a page. Regeneration keeps it, and the page's ``generated``, only while the dataset's
``definition_sha256`` is unchanged (``status`` always), so a run that changes nothing
writes the same bytes. Frontmatter keys this tool does not write (a person's or another
producer's) are kept as written (OKF §4.1), and so is the bundle-root ``index.md``
frontmatter, such as ``title`` and ``license`` (§8.1).

Requires GDAL's Python bindings (the ``fgdb`` extra), same as ``layers-json``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import shlex
import sys
import textwrap
import zipfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from layers_json import ossie
from layers_json.layers_from_aprx import (
    EXIT_EMPTY,
    EXIT_ERROR,
    build_parser,
    check_limits,
    finish,
    stale_message,
    warn,
    write_or_check,
)

OKF_VERSION = "0.3"
KEPT = ("verified", "status", "stale_after")  # what a person edits; carried across regeneration
# The page keys this tool writes; any other key on a page is kept as written (OKF §4.1).
OWNED = frozenset(
    "type title description resource tags generated definition_sha256 source table_name"
    " primary_key srid row_count valid_time sources".split()
)
SKILL = "references/skills/layers-json/SKILL.md"


def producer() -> str:
    """The ``<producer>/<version>`` actor this tool records as ``generated.by`` (OKF §7)."""
    try:
        return f"layers-json/{version('layers-json')}"
    except PackageNotFoundError:  # running from a source tree with no dist-info
        return "layers-json/unknown"


def stamp(when: dt.datetime) -> str:
    """OKF §5: every timestamp-valued key is an ISO 8601 datetime with an explicit offset.

    A naive input is refused rather than assumed. ``astimezone`` reads one as *local*
    time, so on any machine off UTC the result is a shifted instant still labelled
    ``Z`` — a wrong answer wearing the explicit offset §5 asks for. Both callers here
    pass aware values; ``write_bundle(at=...)`` is public, and this is its guard.
    """
    if when.tzinfo is None or when.tzinfo.utcoffset(when) is None:
        raise ValueError(f"{when!r} is naive; OKF §5 needs an explicit UTC offset.")
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def path_field(path: Path) -> str:
    """A path-valued field a consumer can actually follow (OKF §6.2).

    §6.2 reads a leading ``/`` as *bundle-relative*, so a local absolute path is
    indistinguishable from a path into the bundle — ``/data/NorthSea.gdb`` would
    resolve against the bundle root. A local workspace therefore goes out as a
    ``file://`` URL, the unambiguous third form. An enterprise workspace label
    (``host:port/database``, never a filesystem path) is left as written.
    """
    return path.as_uri() if path.is_absolute() else str(path)


def source(sid: str, path: Path, title: str) -> dict:
    """One ``sources`` entry, carrying `last_modified` when the workspace is readable.

    `last_modified` is OKF's recency signal for the *source* (§5.1), distinct from
    `generated.at`, which dates this document. An enterprise workspace label has no
    file to stat, and a GDB can move between runs — neither is an error, the signal
    is simply absent, which §5.1 permits.
    """
    entry = {"id": sid, "resource": path_field(path), "title": title}
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return entry
    entry["last_modified"] = stamp(dt.datetime.fromtimestamp(mtime, dt.timezone.utc))
    return entry


# ---------------------------------------------------------------------------
# YAML frontmatter — JSON is a subset of YAML 1.2, so json.dumps is the quoter
# ---------------------------------------------------------------------------
def _scalar(value) -> str:
    return ossie.yaml_safe(json.dumps(value, ensure_ascii=False))


def _flow_map(mapping: dict) -> str:
    """``{ key: "value", ... }`` — the form the OKF spec uses for `generated` etc."""
    return "{ " + ", ".join(f"{k}: {_scalar(v)}" for k, v in mapping.items()) + " }"


class Raw(str):
    """A frontmatter entry (``key: ...`` plus its indented lines) copied as written.

    Kept keys are a person's edit, in whatever YAML they wrote. Copying the text
    keeps it exact and keeps the CLI free of a YAML parser.
    """


def frontmatter(pairs: list[tuple[str, object]]) -> str:
    """Render ordered key/value pairs as a YAML frontmatter block.

    Handles the three shapes OKF frontmatter actually uses: scalars and scalar
    lists (JSON), mappings (flow), and lists of mappings (block list of flow
    mappings, so `sources` stays readable). Empty values are dropped — an absent
    optional field carries meaning in OKF, an empty one does not.
    """
    lines = ["---"]
    for key, value in pairs:
        if isinstance(value, Raw):  # carried verbatim from the page this run replaces
            lines.append(value)
            continue
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, dict):
            lines.append(f"{key}: {_flow_map(value)}")
        elif isinstance(value, list) and isinstance(value[0], dict):
            lines.append(f"{key}:")
            lines += [f"  - {_flow_map(entry)}" for entry in value]
        else:
            lines.append(f"{key}: {_scalar(value)}")
    lines.append("---")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Concept documents
# ---------------------------------------------------------------------------
def _cell(text: str) -> str:
    """Make a string safe inside a markdown table cell or a link label.

    Backslash goes first: escaping it after the pipe would turn the ``\\|`` this
    just inserted back into an escaped backslash followed by a live cell break.
    Brackets are escaped for the link labels ``index()`` builds from layer names.
    Every line break goes, ``\\r`` too: a data value such as ``"psi\\r psi"`` would
    otherwise break the row, and ``--check`` reads it back as ``\\n`` and never matches.
    """
    out = str(text).replace("\\", "\\\\")
    for char in "|[]":
        out = out.replace(char, f"\\{char}")
    return " ".join(out.splitlines()).strip()


def _one_line(text: str, width: int = 300) -> str:
    """Collapse to a single line for `description`; the full text stays in the body."""
    return textwrap.shorten(" ".join(text.split()), width=width, placeholder=" …")


def describe(ds: dict) -> str:
    """Fall back to a generated sentence when the source carries no summary."""
    geometry = _geometry(ds)
    kind = f"{geometry['dimension']['spatial']['type']} layer" if geometry else "table"
    return f"Ossie dataset '{ds['name']}', a {kind} with {len(ds.get('fields', []))} fields."


def _geometry(ds: dict) -> dict | None:
    return next((f for f in ds.get("fields", []) if f.get("datatype") == "Geometry"), None)


def store(uri: str) -> tuple[str, str, str]:
    """``(tag, title, prose)`` for the store a layer's ``uri`` names."""
    parent = Path(uri).parent
    if parent.suffix.lower() == ".gdb":
        return "filegdb", f"File GDB {parent.name}", "File GDB"
    return "postgis", f"PostGIS database {parent.name}", "database"


def digest(obj) -> str:
    """SHA-256 of canonical JSON: what ``definition_sha256`` pins."""
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def concept_stem(ds: dict) -> str:
    """The page's file name. A dataset name is free text and ``../elsewhere`` is one."""
    stem = ds["name"].replace(" ", "_")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", stem):
        raise ValueError(
            f"Dataset '{ds['name']}' cannot name a concept file: use ASCII letters, digits, "
            "underscores and spaces."
        )
    return stem


def _values(field: dict) -> str:
    geo = ossie._ext(field, ossie.GEO) or {}
    if geo.get("codes"):
        return "coded, see below"
    if geo.get("range"):
        return f"range {_cell(geo['range'][0])} to {_cell(geo['range'][1])}"
    ai = ossie._context(field)
    return ", ".join(f"`{_cell(v)}`" for v in ai.get("sample_values") or [])


def _kind(field: dict) -> str:
    spatial = (field.get("dimension") or {}).get("spatial")
    if spatial:
        return f"{spatial['type']} geometry" + (
            f", EPSG:{spatial['srid']}" if "srid" in spatial else ""
        )
    arcgis = ossie._ext(field, ossie.ESRI) or {}
    unit = (ossie._ext(field, ossie.GEO) or {}).get("unit")
    kind = arcgis.get("dtype") or field.get("datatype", "")
    return kind + (f" ({unit})" if unit else "")


def schema_table(ds: dict) -> list[str]:
    rows = ["# Schema", "", "| Field | Type | Description | Values |", "|---|---|---|---|"]
    for field in ds.get("fields", []):
        rows.append(
            f"| `{_cell(field['name'])}` | {_cell(_kind(field))} | "
            f"{_cell(field.get('description', ''))} | {_values(field)} |"
        )
    return rows


def domain_tables(ds: dict) -> list[str]:
    """One table per coded field — the domains and subtypes, decoded."""
    rows = []
    for field in ds.get("fields", []):
        codes = (ossie._ext(field, ossie.GEO) or {}).get("codes")
        if codes:
            rows += ["", f"## `{field['name']}`", "", "| Code | Value |", "|---|---|"]
            rows += [f"| `{_cell(c['value'])}` | {_cell(c['label'])} |" for c in codes]
    return ["# Codes", *rows] if rows else []


def hint_sections(ds: dict) -> list[str]:
    """The query hints a text-to-SQL agent reads, one section per field."""
    rows = []
    for field in ds.get("fields", []):
        hints = ossie._hints(ossie._context(field))
        if hints:
            rows += ["", f"## `{field['name']}`", "", *[f"- {h}" for h in hints]]
    return ["# Query hints", *rows] if rows else []


def _join(rel: dict) -> str:
    parts = []
    if rel.get("from_columns"):
        parts.append(
            " and ".join(
                f"`{a}` = `{b}`" for a, b in zip(rel["from_columns"], rel.get("to_columns", []))
            )
        )
    if spatial := rel.get("spatial"):
        text = f"spatial {spatial.get('predicate') or spatial.get('relate') or 'relation'}"
        parts.append(text + (f" {spatial['distance']} m" if "distance" in spatial else ""))
    if "temporal" in rel:
        temporal = rel["temporal"]
        text = f"temporal {temporal.get('predicate') or 'relation'}"
        parts.append(text + (f" {temporal['duration']} s" if "duration" in temporal else ""))
    return "; ".join(parts)


def relationship_table(ds: dict, model: dict, stems: dict[str, str]) -> list[str]:
    rows = []
    for rel in model.get("relationships", []):
        if ds["name"] not in (rel["from"], rel["to"]):
            continue
        other = rel["to"] if rel["from"] == ds["name"] else rel["from"]
        link = f"[{_cell(other)}]({stems[other]}.md)" if other in stems else f"`{_cell(other)}`"
        direction = "to" if rel["from"] == ds["name"] else "from"
        rows.append(f"| `{_cell(rel['name'])}` | {direction} {link} | {_cell(_join(rel))} |")
    if not rows:
        return []
    return ["# Relationships", "", "| Name | With | Join |", "|---|---|---|", *rows]


def concept(
    ds: dict,
    model: dict,
    stems: dict[str, str],
    *,
    aprx: Path,
    sha: str,
    generated,
    kept: list[tuple[str, object]],
) -> str:
    """One OKF concept document for one dataset of the model."""
    arcgis = ossie._ext(ds, ossie.ESRI) or {}
    geo = ossie._ext(ds, ossie.GEO) or {}
    geometry = _geometry(ds)
    spatial = geometry["dimension"]["spatial"] if geometry else None
    summary = ds.get("description", "")
    uri = arcgis.get("uri", "")
    sources = [
        {
            "id": "model",
            "resource": f"/{model['name']}.ossie.json",
            "title": "Apache Ossie semantic model",
        }
    ]
    tag, store_prose = "overlay", ""
    if uri and arcgis.get("service"):
        tag, store_prose = "service", "service"
        sources.append({"id": "service", "resource": uri, "title": "ArcGIS service"})
    elif uri:
        tag, store_title, store_prose = store(uri)
        sources += [source("gdb", Path(uri).parent, store_title)]
    if uri:
        sources.append(source("aprx", aprx, f"ArcGIS project {aprx.name}"))
    prefix = (ossie._ext(model, ossie.ESRI) or {}).get("source_prefix")
    head = [
        ("type", "Ossie Dataset"),
        ("title", ds["name"]),
        ("description", _one_line(summary) if summary else describe(ds)),
        ("resource", path_field(Path(uri)) if uri and tag != "service" else uri),
        ("tags", ["ossie", "dataset", tag, spatial["type"] if spatial else "table"]),
        ("generated", generated),
        *kept,
        ("definition_sha256", sha),
        ("source", ds["source"]),
        ("table_name", ds["source"].removeprefix(f"{prefix}.") if prefix else ds["source"]),
        ("primary_key", ds.get("primary_key")),
        ("srid", spatial.get("srid") if spatial else None),
        ("row_count", geo.get("row_count")),
        ("valid_time", ds.get("valid_time")),
        ("sources", sources),
    ]
    written = {k for k, v in head if not isinstance(v, Raw)}
    assert written <= OWNED.union(KEPT), "add the new key to OWNED"
    facts = [f"Ossie dataset over `{_cell(ds['source'])}`"]
    if ds.get("primary_key"):
        facts.append("primary key " + ", ".join(f"`{k}`" for k in ds["primary_key"]))
    if geometry:
        facts.append(_kind(geometry))
    if geo.get("row_count") is not None:
        facts.append(f"{geo['row_count']:,} rows")
    if index := geo.get("spatial_index"):
        level = f" resolution {index['resolution']}" if "resolution" in index else ""
        facts.append(f"{index['type'].upper()}{level} spatial index on `{_cell(index['field'])}`")
    line = ", ".join(facts) + ".[^model]"
    if valid := ds.get("valid_time"):
        line += (
            f" Valid time: `{valid['start']}` to `{valid['end']}`"
            + (" (the end is included)." if valid.get("end_inclusive") else ".")
            if "start" in valid
            else f" Valid at `{valid['instant']}`."
        )
    body = [frontmatter(head), ""]
    if summary:
        body += [summary.strip(), ""]
    body += [line, "", *schema_table(ds)]
    for section in (
        domain_tables(ds),
        hint_sections(ds),
        relationship_table(ds, model, stems),
    ):
        if section:
            body += ["", *section]
    notes = ["", "[^model]: Apache Ossie semantic model"]
    if store_prose and tag != "service":
        read = []
        if arcgis.get("uri_srid"):
            read.append(f"EPSG:{arcgis['uri_srid']}")
        if arcgis.get("count") is not None:
            read.append(f"{arcgis['count']:,} features")
        body += [
            "",
            f"Field names, types, domains and sampled values come from the {store_prose}"
            + (f" ({', '.join(read)})" if read else "")
            + ";[^gdb] layer name, aliases and hidden fields come from the map layer.[^aprx]",
        ]
        notes += [f"[^gdb]: {store_prose[0].upper() + store_prose[1:]}", "[^aprx]: ArcGIS project"]
    body += [*notes, ""]
    return "\n".join(body)


def index(model: dict, stems: dict[str, str], kept: dict[str, str] | None = None) -> str:
    """The bundle-root ``index.md``; ``kept`` is its existing frontmatter, kept as written (§8.1)."""
    head: list[tuple[str, object]] = [("okf_version", OKF_VERSION)]
    head += [(k, Raw(v)) for k, v in (kept or {}).items() if k != "okf_version"]
    rows = [frontmatter(head), ""]
    for heading, wanted in (("Feature Layers", True), ("Tables", False)):
        group = [ds for ds in model["datasets"] if bool(_geometry(ds)) is wanted]
        if not group:
            continue
        rows += [f"# {heading}", ""]
        for ds in group:
            text = _one_line(ds["description"], 160) if ds.get("description") else describe(ds)
            rows.append(f"* [{_cell(ds['name'])}](datasets/{stems[ds['name']]}.md) - {text}")
        rows.append("")
    rows += [
        "# Model",
        "",
        f"* [{_cell(model['name'])}]({model['name']}.ossie.json) - the Apache Ossie semantic "
        "model; every page above is a view of one of its datasets.",
        "",
        "# References",
        "",
        f"* [layers-json skill]({SKILL}) - how to regenerate, read and query this bundle.",
        "",
    ]
    return "\n".join(rows)


def skill(model: dict, aprx: Path, root: Path, ddb: Path | None = None) -> str:
    """K6: what an agent needs to regenerate, read and query the bundle.

    ``root`` and ``ddb`` are absolute: a skill linked into an agent's skills folder
    cannot find the bundle by a path relative to itself.
    """
    name = model["name"]
    tables = [ds["name"] for ds in model["datasets"]]
    shown = ", ".join(tables[:5]) + (f" and {len(tables) - 5} more" if len(tables) > 5 else "")
    # Agent Skills frontmatter (pi, Hermes): `name` must match this folder; the description routes.
    about = (
        f"Find datasets, columns, codes, keys and relationships in the {name} geodata catalog "
        f"({shown}) and write correct SQL against them. Use for any question about {name} "
        f"data, or to regenerate or check this bundle."
    )
    return f"""---
name: layers-json
description: {_scalar(about[:1024])}
---

# layers-json bundle: {name}

The bundle root is `{root}`; paths below are relative to it.
When `layer_search` and `layer_get` tools are available (`layers-mcp`), use them to find a
dataset before reading files.

## Regenerate

    layers-okf {shlex.quote(aprx.name)} -o {shlex.quote(str(root))} [--ddb DB.ddb] [--overlay layers.overlay.json]
    layers-okf {shlex.quote(aprx.name)} -o {shlex.quote(str(root))} --check     # exit 1 when a file here is stale

Never edit a generated file. Authored knowledge (valid time, units, keys, relationships)
goes in the overlay; `layers-json suggest {aprx.name}` proposes entries with evidence.

## Read

- `{name}.ossie.json` is normative: an Apache Ossie model with the geo core
  (`Geometry` fields with `dimension.spatial`, dataset `valid_time`, spatial and temporal
  relationships). `OSSIE_GEO` extensions carry codes, ranges, units and observed statistics.
- `datasets/<Table>.md` is one page per dataset; `index.md` lists them.
- Layers.json is a view: `layers_json.ossie.model_to_layers(model)`, or
  `layers_json.layers.Layers.load("{name}.ossie.json")`.
{database(ddb)}
## Query

- A dataset's `source` is the `DATABASE.SCHEMA.table` to select from. For a DuckDB export,
  the catalog is named after the `.ddb` file, so `source` works as is.
- Field `ai_context.instructions` are the query hints; `match` and `cast` say how a value
  compares (`upper`: uppercase the literal; `cast`: cast the literal to that SQL type).
- A relationship with `from_columns` is an equality join (many-to-one). One with `spatial`
  or `temporal` is a predicate join (many-to-many): `within_distance` is in metres,
  `within_time` in seconds.
- DuckDB installs `spatial` with the export but does not autoload it. A
  `TIMESTAMP WITH TIME ZONE` date compares in the session's time zone, so a date filter is off
  by a day unless it is UTC. If this skill names a database, its query command already does
  both; anywhere else, run `LOAD spatial;` and `SET TimeZone = 'UTC';` first.
- Geometry is stored in the field's `srid`; EPSG:4326 is longitude/latitude. Measure metres
  in a projected CRS, both sides transformed:
  `ST_Transform(geometry, 'EPSG:<srid>', 'EPSG:<metric>', always_xy := true)`. A spatial
  relationship's `ai_context` names the metric CRS.
- `OSSIE_GEO.stats.value_counts` (in `describe`, or the model) is what the data holds. When
  it disagrees with `codes`, the codes are out of date: match the data.

## Trust

`verified`, `status` and `stale_after` on a page carry over regeneration while its
`definition_sha256` is unchanged. A changed definition drops `verified` and says so in `log.md`.
"""


def database(ddb: Path | None) -> str:
    """The skill's ``## Database`` section: where the ``--ddb`` export is and how to query it."""
    if ddb is None:
        return ""
    # -readonly guards only the file: .shell, COPY TO and read_csv still run until .safe_mode.
    # SQL goes in a quoted heredoc: the shell expands $(...) inside -c "..." before DuckDB runs.
    command = (
        f"duckdb -init /dev/null -readonly {shlex.quote(str(ddb))}"
        " -cmd \"LOAD spatial; SET TimeZone = 'UTC'\" -cmd \".safe_mode\" <<'SQL'\n    <SQL>\n    SQL"
    )
    return f"""
## Database

The datasets are tables in the DuckDB export `{ddb}`. Query it read-only; never write to it:

    {command}

Keep this prefix exactly, so one permission rule can allow it. `.safe_mode` blocks shell
commands, file access and `SET`: put no `SET` in the SQL. Pass the SQL only in the quoted
heredoc, never in `-c "..."`: the shell expands `$(...)` and backticks inside double quotes
before DuckDB starts. Add `-csv` or `-json` before `<<'SQL'` for machine-readable output.
"""


def log_text(existing: str, day: str, changes: list[str]) -> str:
    """OKF §9: date-grouped, newest first; a second run on the same day joins its group."""
    title, group = "# Update Log\n", f"## {day}\n"
    rest = existing.removeprefix(title).lstrip("\n")
    lines = "".join(f"* {c}\n" for c in changes)
    if rest.startswith(group):
        return f"{title}\n{group}{lines}{rest.removeprefix(group)}"
    return f"{title}\n{group}{lines}" + (f"\n{rest}" if rest else "")


def read_head(text: str) -> dict[str, str]:
    """Top-level frontmatter keys of a page -> their raw text (key line plus indented lines)."""
    if not text.startswith("---\n"):
        return {}
    block, sep, _ = text[4:].partition("\n---\n")
    if not sep:
        return {}
    raw: dict[str, str] = {}
    key = None
    for line in block.splitlines():
        if line and not line[0].isspace() and ":" in line:
            key = line.split(":", 1)[0].strip()
            raw[key] = line
        elif key is not None:
            raw[key] += "\n" + line
    return raw


def _json_value(raw: str | None):
    """The value of a ``key: <json>`` line this writer produced; None for anything else."""
    if raw is None:
        return None
    try:
        return json.loads(raw.partition(":")[2])
    except json.JSONDecodeError:
        return None


def _deleted_last(log: str, path: str) -> bool:
    """True when the newest ``log.md`` entry for ``path`` is its Deletion (newest first)."""
    gone, seen = log.find(f"**Deletion**: `{path}`"), log.find(f"]({path})")
    return gone != -1 and (seen == -1 or gone < seen)


def pages_view(model: dict) -> dict:
    """``model`` without what pruning drops (``ossie._sampled``): the pages show it."""
    datasets = [
        ds | {"fields": [f for f in ds.get("fields", []) if ossie._sampled(f)]}
        for ds in model["datasets"]
        if ossie._sampled(ds)
    ]
    return model | {"datasets": datasets}


def render(
    model: dict,
    out: Path,
    *,
    aprx: Path,
    at: dt.datetime | None = None,
    fresh_days: int | None = None,
    ddb: Path | None = None,
) -> tuple[dict[Path, str], list[str], list[str]]:
    """``(files, log entries, unlisted pages)`` for the bundle at ``out``; nothing is written.

    The pages already in ``out`` decide what carries forward and what the log says.
    """
    at_text = stamp(at or dt.datetime.now(dt.timezone.utc))
    # Pages prune what Layers.json prunes; NAME.ossie.json keeps every field, and the
    # definition hash is of the full dataset.
    definitions = {ds["name"]: digest(ds) for ds in model["datasets"]}
    shown = pages_view(model)
    stems: dict[str, str] = {}
    for ds in shown["datasets"]:
        stem = concept_stem(ds)
        if stem.casefold() in {s.casefold() for s in stems.values()}:
            raise ValueError(f"Dataset '{ds['name']}' collides with another concept file name.")
        stems[ds["name"]] = stem
    prior = {
        page.relative_to(out).as_posix(): read_head(page.read_text(encoding="utf-8"))
        for page in sorted((out / "datasets").glob("*.md"))
    }
    root = out / "index.md"
    old_root = read_head(root.read_text(encoding="utf-8")) if root.is_file() else {}
    files: dict[Path, str] = {root: index(shown, stems, old_root)}
    log = out / "log.md"
    existing = log.read_text(encoding="utf-8") if log.is_file() else ""
    changes: list[str] = []
    for ds in shown["datasets"]:
        path = f"datasets/{stems[ds['name']]}.md"
        sha = definitions[ds["name"]]
        old = prior.get(path, {})
        same = _json_value(old.get("definition_sha256")) == sha
        kept: list[tuple[str, object]] = [
            (k, Raw(old[k])) for k in KEPT if k in old and (same or k == "status")
        ]
        uri = (ossie._ext(ds, ossie.ESRI) or {}).get("uri", "")
        if fresh_days is not None and "stale_after" not in dict(kept) and uri:
            try:
                mtime = Path(uri).parent.stat().st_mtime
            except OSError:
                mtime = None
            if mtime is not None:
                when = dt.datetime.fromtimestamp(mtime, dt.timezone.utc)
                kept.append(("stale_after", stamp(when + dt.timedelta(days=fresh_days))))
        # After stale_after, so the next run, which keeps it via KEPT, writes the same order.
        kept += [(k, Raw(v)) for k, v in old.items() if k not in OWNED and k not in KEPT]
        generated = (
            Raw(old["generated"])
            if same and "generated" in old
            else {"by": producer(), "at": at_text}
        )
        files[out / path] = concept(
            ds, shown, stems, aprx=aprx, sha=sha, generated=generated, kept=kept
        )
        link = f"[{ds['name']}]({path})"
        again = " It is a page again." if old and _deleted_last(existing, path) else ""
        if not old:
            changes.append(f"**Creation**: dataset {link}.")
        elif not same:
            dropped = " Its verification was dropped." if "verified" in old else ""
            changes.append(f"**Update**: the definition of {link} changed.{dropped}{again}")
        elif again:
            changes.append(f"**Update**: {link}.{again}")
    listed = {p.relative_to(out).as_posix() for p in files}
    pruned = {
        f"datasets/{ds['name'].replace(' ', '_')}.md"
        for ds in model["datasets"]
        if not ossie._sampled(ds)
    }
    for path in sorted(set(prior) - listed):
        if _deleted_last(existing, path):  # the file stays: log its removal once
            continue
        why = "has no sampled values" if path in pruned else "is no longer in the model"
        changes.append(f"**Deletion**: `{path}` {why}; the file was left in place.")
    if not prior:
        changes = [
            f"**Initialization**: generated {len(shown['datasets'])} dataset concepts of {model['name']}."
        ]
    files[out / f"{model['name']}.ossie.json"] = ossie.dumps(model)
    files[out / SKILL] = skill(shown, aprx, out.resolve(), ddb and ddb.resolve())
    if changes:
        files[log] = log_text(existing, at_text[:10], changes)
    unlisted = (
        sorted(
            p.relative_to(out).as_posix()
            for p in out.rglob("*.md")
            if p not in files and p.name != "log.md"
        )
        if out.is_dir()
        else []
    )
    return files, changes, unlisted


def write_bundle(
    model: dict,
    out: Path,
    *,
    aprx: Path,
    at: dt.datetime | None = None,
    fresh_days: int | None = None,
    ddb: Path | None = None,
) -> list[Path]:
    """Write the bundle; returns every file written, ``index.md`` first.

    Pages no longer in the model are warned about, never deleted: ``-o`` can be any
    directory the user chose, and this tool has no business removing files it did
    not write.
    """
    files, _changes, unlisted = render(model, out, aprx=aprx, at=at, fresh_days=fresh_days, ddb=ddb)
    write_or_check(files, {}, check=False)
    if unlisted:
        print(
            f"warning: {out} still holds {len(unlisted)} unlisted: {', '.join(unlisted)}",
            file=sys.stderr,
        )
    return list(files)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser("Author an OKF v0.3 knowledge bundle from an .aprx + File GDB.")
    ossie.add_model_arguments(parser)
    parser.add_argument(
        "--fresh-days",
        type=int,
        default=None,
        help="stale_after = the source's modification time plus this many days",
    )
    args = parser.parse_args(argv)
    check_limits(parser, args)

    report: dict = {"command": "layers-okf"}
    try:
        model = ossie.model_from_args(args, report)
        if model is None:
            return finish(
                args, report, EXIT_EMPTY, "Did not find any feature layers to process :-("
            )
        files, changes, unlisted = render(
            model,
            args.out,
            aprx=args.aprx.resolve(),
            fresh_days=args.fresh_days,
            ddb=args.ddb,
        )
        report["counts"] = {"datasets": len(model["datasets"]), "changes": len(changes)}
        report["changes"] = changes
        if unlisted:
            warn(f"{args.out} still holds {len(unlisted)} unlisted: {', '.join(unlisted)}")
        code = write_or_check(files, report, check=args.check)
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as exc:
        print(f"error: {exc}", file=sys.stderr)
        report["error"] = str(exc)
        return finish(args, report, EXIT_ERROR)
    if args.check:
        return finish(args, report, code, stale_message(report))
    return finish(args, report, code, f"Wrote {len(model['datasets'])} concepts to {args.out}.")


if __name__ == "__main__":
    raise SystemExit(main())
