"""Unit coverage for the OKF bundle author.

The reading half is ``layers_from_aprx``'s and is covered there; what is new here
is the *writing*, so these build ``Layer`` objects directly (no .aprx, no GDB, no
GDAL), turn them into the Ossie model, and assert the bundle comes out conformant
with OKF v0.3 §11: every concept parses as YAML frontmatter carrying a non-empty
``type``, and ``index.md`` carries ``okf_version`` plus any bundle metadata it had.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from layers_json import catalog, layers_from_aprx, ossie
from layers_json import okf_from_aprx as okf

yaml = pytest.importorskip("yaml", reason="frontmatter parsing check needs PyYAML")
AT = dt.datetime(2026, 8, 11, 12, 0, tzinfo=dt.timezone.utc)
APRX = Path("/data/NorthSea.aprx")


@pytest.fixture
def layers():
    """One feature layer with a domain, a hint and a pipe in a value; one table."""
    wells = catalog.Layer(
        name="Deep Wells",
        table_name="Deep_Wells",
        uri="/data/NorthSea.gdb/Wellbores",
        alias="wellbores",
        stype="Point",
        display="NAME",
        subtype="STATUS",
        hints=["Offshore wellbores. One row per bore."],
        summary="Offshore wellbores. One row per bore.",
        columns=[
            catalog.Column(
                name="STATUS",
                alias="status",
                dtype="Integer",
                keyval={"1": "Active", "2": "Idle"},
                hints=["Use 'STATUS=1' for 'active'."],
                values=["1", "2"],
            ),
            catalog.Column(
                name="NAME",
                alias="name",
                dtype="String",
                values=["A|B", "C"],
                description="Well name",
            ),
        ],
    )
    tops = catalog.Layer(
        name="Tops",
        table_name="Tops",
        uri="/data/NorthSea.gdb/Tops",
        alias="tops",
        stype="Table",
        columns=[
            catalog.Column(
                name="DEPTH", alias="depth", dtype="Double", minmax=[0, 5000], values=["10"]
            )
        ],
    )
    return [wells, tops]


def model_of(layers, **kw) -> dict:
    return ossie.build_model(layers, name="NorthSea", **kw)


def _split(text: str) -> tuple[dict, str]:
    """Return (frontmatter, body) for an OKF document."""
    assert text.startswith("---\n")
    _, block, body = text.split("---\n", 2)
    return yaml.safe_load(block) or {}, body


def _page(layer, aprx: Path = APRX) -> tuple[dict, str]:
    files, _, _ = okf.render(model_of([layer]), Path("/nonexistent"), aprx=aprx, at=AT)
    return _split(files[Path(f"/nonexistent/datasets/{layer.table_name}.md")])


def test_concept_names_the_store_the_uri_points_at() -> None:
    # A --pg-table layer reaches this writer too, and claiming a File GDB there
    # would cite a store that does not exist.
    pg = catalog.Layer(
        name="Sites",
        table_name="Sites",
        uri="localhost:5433/nsgdb/ns.sites",
        alias="sites",
        stype="Polygon",
        display="site_name",
        columns=[catalog.Column(name="site_name", alias="site name", dtype="String", values=["a"])],
    )

    front, body = _page(pg)

    assert front["tags"] == ["ossie", "dataset", "postgis", "polygon"]
    assert front["sources"][1]["title"] == "PostGIS database nsgdb"
    assert "come from the database;" in body
    assert "[^gdb]: Database" in body


def test_concept_still_cites_a_file_gdb_by_name(layers) -> None:
    front, body = _page(layers[0])

    assert front["tags"] == ["ossie", "dataset", "filegdb", "point"]
    assert front["sources"][1]["title"] == "File GDB NorthSea.gdb"
    # Not "File Gdb" — the footnote label is not title-cased.
    assert "[^gdb]: File GDB" in body


def test_bundle_is_conformant(tmp_path: Path, layers) -> None:
    written = okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)

    assert [p.relative_to(tmp_path).as_posix() for p in written] == [
        "index.md",
        "datasets/Deep_Wells.md",
        "datasets/Tops.md",
        "NorthSea.ossie.json",
        okf.SKILL,
        "log.md",
    ]
    meta, body = _split((tmp_path / "datasets/Deep_Wells.md").read_text(encoding="UTF-8"))
    # §11.2: type is the one always-required key.
    assert meta["type"] == "Ossie Dataset"
    assert meta["title"] == "Deep Wells"
    assert meta["table_name"] == "Deep_Wells"
    assert meta["generated"] == {"by": okf.producer(), "at": "2026-08-11T12:00:00Z"}
    assert len(meta["definition_sha256"]) == 64
    assert "\n" not in meta["description"]
    assert "One row per bore." in body
    # A pipe in a sampled value must not break the schema table.
    assert "| `A\\|B`" in body
    assert "| `NAME` | String | Well name |" in body
    assert "| `1` | Active |" in body  # decoded domain
    assert "Use 'STATUS=1' for 'active'." in body

    table_meta, table_body = _split((tmp_path / "datasets/Tops.md").read_text(encoding="UTF-8"))
    assert table_meta["tags"][-1] == "table"
    # Empty optionals are dropped, not emitted blank: absence carries meaning in OKF.
    assert "srid" not in table_meta and "valid_time" not in table_meta
    assert "range 0 to 5000" in table_body
    # K1: the model at the root is the normative file the pages are views of.
    model = json.loads((tmp_path / "NorthSea.ossie.json").read_text(encoding="UTF-8"))
    assert [ds["name"] for ds in model["datasets"]] == ["Deep Wells", "Tops"]
    assert "**Initialization**" in (tmp_path / "log.md").read_text(encoding="UTF-8")


def test_skill_has_the_agent_skills_frontmatter_pi_and_hermes_route_on(
    tmp_path: Path, layers
) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    skill = tmp_path / okf.SKILL

    meta, body = _split(skill.read_text(encoding="UTF-8"))

    # agentskills.io: name matches the parent folder; description is 1-1024 characters.
    assert meta["name"] == skill.parent.name == "layers-json"
    assert 0 < len(meta["description"]) <= 1024
    assert "Deep Wells, Tops" in meta["description"]
    assert body.startswith("\n# layers-json bundle: NorthSea")
    # The DuckDB facts without which a query runs but answers wrong.
    for fact in ("LOAD spatial;", "always_xy := true", "SET TimeZone = 'UTC';", "value_counts"):
        assert fact in body
    # Absolute: a skill linked into ~/.claude/skills cannot count folders up to the bundle.
    assert f"The bundle root is `{tmp_path.resolve()}`" in body
    assert "## Database" not in body  # no --ddb, no database to name


def test_skill_names_the_ddb_and_a_read_only_command_to_query_it(tmp_path: Path, layers) -> None:
    ddb = tmp_path / "my data" / "NorthSea.ddb"  # a space: the command must quote the path

    root = tmp_path / "my data" / "okf"  # the regeneration commands must quote it too

    okf.write_bundle(model_of(layers), root, aprx=APRX, at=AT, ddb=ddb)
    body = (root / okf.SKILL).read_text(encoding="UTF-8")

    assert f"DuckDB export `{ddb}`" in body
    assert f"-o '{root.resolve()}' --check" in body
    # safe mode after the setup: an allowlisted prefix cannot be extended into a shell or a file write
    assert (
        f"duckdb -init /dev/null -readonly '{ddb}' -cmd \"LOAD spatial; SET TimeZone = 'UTC'\""
        " -cmd \".safe_mode\" <<'SQL'\n    <SQL>\n    SQL\n"
    ) in body
    # the shell expands $(...) inside -c "..." before safe mode can see it
    assert '-c "<SQL>"' not in body
    # the Query section must not tell agents to SET what safe mode rejects
    assert "its query command already does" in body


def test_a_dataset_name_that_is_not_an_identifier_cannot_name_a_file(tmp_path: Path) -> None:
    # A layer name is free text; "../elsewhere" is one. There is no fallback.
    model = {
        "version": ossie.VERSION,
        "name": "NorthSea",
        "datasets": [{"name": "../elsewhere", "source": "x", "fields": []}],
    }

    with pytest.raises(ValueError, match="cannot name a concept file"):
        okf.write_bundle(model, tmp_path, aprx=APRX)

    assert not (tmp_path.parent / "elsewhere.md").exists()


def test_a_narrower_rerun_warns_about_the_concepts_it_no_longer_lists(
    tmp_path: Path, layers, capsys
) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX)

    okf.write_bundle(model_of(layers[:1]), tmp_path, aprx=APRX)

    # Warned, never deleted: -o is a directory the user chose.
    assert "datasets/Tops.md" in capsys.readouterr().err
    assert (tmp_path / "datasets/Tops.md").exists()
    log = (tmp_path / "log.md").read_text(encoding="UTF-8")
    assert "**Deletion**: `datasets/Tops.md` is no longer in the model" in log


def test_a_page_that_loses_every_sampled_value_is_logged_once(tmp_path: Path, layers) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    layers[1].columns[0].values = []  # Tops: nothing sampled, so it is pruned

    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    log = (tmp_path / "log.md").read_text(encoding="UTF-8")
    files, changes, _ = okf.render(model_of(layers), tmp_path, aprx=APRX, at=AT)

    assert "**Deletion**: `datasets/Tops.md` has no sampled values" in log
    assert changes == []  # a third run logs nothing: --check stays clean
    assert files.get(tmp_path / "log.md") is None
    assert '"name": "Tops"' in (tmp_path / "NorthSea.ossie.json").read_text(encoding="UTF-8")
    assert "Tops" not in (tmp_path / "index.md").read_text(encoding="UTF-8")


def test_a_returning_page_that_is_pruned_again_is_logged_again(tmp_path: Path, layers) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    values = layers[1].columns[0].values
    layers[1].columns[0].values = []
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    layers[1].columns[0].values = values
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)  # Update: back as a page
    layers[1].columns[0].values = []

    _files, changes, _ = okf.render(model_of(layers), tmp_path, aprx=APRX, at=AT)

    assert changes == [
        "**Deletion**: `datasets/Tops.md` has no sampled values; the file was left in place."
    ]


def test_a_table_cell_holds_no_line_break() -> None:
    # A sampled value with a bare CR broke the row and made --check always stale.
    assert okf._cell("psi\r psi") == "psi  psi"
    assert okf._cell("a\r\nb\nc|d") == "a b c\\|d"


def test_index_lists_every_concept(tmp_path: Path, layers) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX)

    meta, body = _split((tmp_path / "index.md").read_text(encoding="UTF-8"))
    # §8.1: a fresh bundle-root index carries okf_version and nothing else.
    assert meta == {"okf_version": "0.3"}
    assert "* [Deep Wells](datasets/Deep_Wells.md) - Offshore wellbores. One row per bore." in body
    assert "* [Tops](datasets/Tops.md) - Ossie dataset 'Tops', a table with 1 fields." in body
    assert "# Feature Layers" in body and "# Tables" in body
    assert "(NorthSea.ossie.json)" in body and f"({okf.SKILL})" in body


def test_path_fields_are_followable_uris_not_bundle_relative_paths(tmp_path: Path) -> None:
    """§6.2 reads a leading ``/`` as bundle-relative, so a local path goes out as file://."""
    gdb = tmp_path / "NorthSea.gdb"
    gdb.mkdir()
    aprx = tmp_path / "NorthSea.aprx"
    aprx.write_text("", encoding="UTF-8")
    layer = catalog.Layer(
        name="Wells",
        table_name="Wells",
        uri=str(gdb / "Wellbores"),
        alias="wells",
        stype="Point",
        columns=[catalog.Column(name="A", alias="a", dtype="String", values=["v"])],
    )

    front, _ = _page(layer, aprx)

    assert front["resource"] == (gdb / "Wellbores").as_uri()
    assert front["resource"].startswith("file://")
    assert front["sources"][0]["resource"] == "/NorthSea.ossie.json"
    assert front["sources"][1]["resource"] == gdb.as_uri()
    assert front["sources"][2]["resource"] == aprx.as_uri()
    # §5.1: the source's own recency, distinct from generated.at.
    assert front["sources"][1]["last_modified"].endswith("Z")
    assert front["sources"][2]["last_modified"].endswith("Z")


def test_an_enterprise_workspace_label_is_left_alone_and_carries_no_mtime() -> None:
    """``host:port/database`` is not a filesystem path — no file:// scheme, no stat."""
    layer = catalog.Layer(
        name="Sites",
        table_name="Sites",
        uri="dbhost:5432/nsgdb/sde.sites",
        alias="sites",
        stype="Polygon",
        columns=[catalog.Column(name="A", alias="a", dtype="String", values=["v"])],
    )

    front, _ = _page(layer, Path("/p/NorthSea.aprx"))

    assert front["resource"] == "dbhost:5432/nsgdb/sde.sites"
    assert front["sources"][1]["resource"] == "dbhost:5432/nsgdb"
    assert "last_modified" not in front["sources"][1]


def test_every_timestamp_carries_an_explicit_utc_offset() -> None:
    """§5: any offset-bearing input normalizes to the same instant, written as UTC."""
    aware = dt.datetime(2026, 8, 11, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))

    assert okf.stamp(aware) == "2026-08-11T10:00:00Z"
    assert okf.stamp(AT) == "2026-08-11T12:00:00Z"


def test_empty_catalog_exits_3_with_the_message_on_stderr(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setattr(layers_from_aprx, "build_layers", lambda *_args, **_kwargs: [])
    aprx = tmp_path / "NorthSea.aprx"
    aprx.write_text("", encoding="UTF-8")

    assert okf.main([str(aprx), "-o", str(tmp_path / "bundle")]) == layers_from_aprx.EXIT_EMPTY
    captured = capsys.readouterr()
    assert "Did not find any feature layers" in captured.err
    assert "Did not find any feature layers" not in captured.out


def test_a_naive_timestamp_is_refused_rather_than_read_as_local_time(
    tmp_path: Path, layers
) -> None:
    """Assuming local time would stamp a shifted instant ``Z`` — wrong, but explicit-looking."""
    naive = dt.datetime(2026, 8, 11, 12, 0)

    with pytest.raises(ValueError, match="naive"):
        okf.stamp(naive)

    with pytest.raises(ValueError, match="naive"):
        okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=naive)


def test_a_rerun_that_changes_nothing_writes_the_same_bytes(tmp_path: Path, layers) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    later = AT + dt.timedelta(days=3)
    files, changes, _ = okf.render(model_of(layers), tmp_path, aprx=APRX, at=later)

    assert changes == []
    assert tmp_path / "log.md" not in files  # nothing to log, so the log is untouched
    assert all(before[path] == text.encode("utf-8") for path, text in files.items())


def test_trust_carries_forward_while_the_definition_is_unchanged(tmp_path: Path, layers) -> None:
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    page = tmp_path / "datasets/Deep_Wells.md"
    # A person's edit, in plain YAML rather than this writer's JSON style.
    verified = "verified:\n  - by: human:ann\n    at: 2026-08-12T09:00:00Z"
    text = page.read_text(encoding="UTF-8")
    page.write_text(
        text.replace("definition_sha256:", f"{verified}\ndefinition_sha256:"), encoding="UTF-8"
    )

    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT + dt.timedelta(days=1))
    kept, _ = _split(page.read_text(encoding="UTF-8"))
    assert verified in page.read_text(encoding="UTF-8")
    assert kept["generated"]["at"] == "2026-08-11T12:00:00Z"

    layers[0].summary = "Offshore wellbores, revised."
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT + dt.timedelta(days=2))
    dropped, _ = _split(page.read_text(encoding="UTF-8"))
    assert "verified" not in dropped
    assert dropped["generated"]["at"] == "2026-08-13T12:00:00Z"
    log = (tmp_path / "log.md").read_text(encoding="UTF-8")
    assert log.index("## 2026-08-13") < log.index("## 2026-08-11")  # newest first (§9)
    assert "[Deep Wells](datasets/Deep_Wells.md) changed. Its verification was dropped." in log


def test_a_rerun_keeps_bundle_metadata_and_keys_it_does_not_write(tmp_path: Path, layers) -> None:
    """OKF v0.3 §8.1 and §4.1: regeneration MUST keep index.md frontmatter and unknown keys."""
    gdb = tmp_path / "NorthSea.gdb"  # a real workspace, so --fresh-days writes stale_after
    gdb.mkdir()
    layers[0].uri = str(gdb / "Wellbores")
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=AT)
    root, page = tmp_path / "index.md", tmp_path / "datasets/Deep_Wells.md"
    root.write_text(
        root.read_text(encoding="UTF-8").replace(
            'okf_version: "0.3"\n', 'okf_version: "0.2"\ntitle: North Sea\nlicense: CC-BY-4.0\n'
        ),
        encoding="UTF-8",
    )
    owner = "x-acme-owner:\n  - team:subsurface"
    page.write_text(
        page.read_text(encoding="UTF-8").replace("sources:", f"{owner}\nsources:"),
        encoding="UTF-8",
    )

    layers[0].summary = "Offshore wellbores, revised."  # a definition change keeps them too
    later = AT + dt.timedelta(days=1)
    okf.write_bundle(model_of(layers), tmp_path, aprx=APRX, at=later, fresh_days=30)
    meta, _ = _split(root.read_text(encoding="UTF-8"))
    assert meta == {"okf_version": "0.3", "title": "North Sea", "license": "CC-BY-4.0"}
    assert owner in page.read_text(encoding="UTF-8")
    head, _ = _split(page.read_text(encoding="UTF-8"))
    assert head["x-acme-owner"] == ["team:subsurface"] and "stale_after" in head

    # The kept keys keep their place: a rerun that changes nothing writes the same bytes.
    files, changes, _ = okf.render(
        model_of(layers), tmp_path, aprx=APRX, at=later + dt.timedelta(days=1), fresh_days=30
    )
    assert changes == []
    assert all(path.read_text(encoding="utf-8") == text for path, text in files.items())


def test_fresh_days_sets_stale_after_from_the_source(tmp_path: Path) -> None:
    gdb = tmp_path / "NorthSea.gdb"
    gdb.mkdir()
    layer = catalog.Layer(
        name="Wells",
        table_name="Wells",
        uri=str(gdb / "Wellbores"),
        alias="wells",
        stype="Point",
        columns=[catalog.Column(name="A", alias="a", dtype="String", values=["v"])],
    )
    files, _, _ = okf.render(model_of([layer]), tmp_path / "b", aprx=APRX, at=AT, fresh_days=30)

    front, _ = _split(files[tmp_path / "b/datasets/Wells.md"])
    mtime = dt.datetime.fromtimestamp(gdb.stat().st_mtime, dt.timezone.utc)
    assert front["stale_after"] == okf.stamp(mtime + dt.timedelta(days=30))
