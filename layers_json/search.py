"""Catalog lookup for agents: ``layer_search`` and ``layer_get`` (A5).

Moved from nanomap's ``tools/catalog.py`` (hermes-map carries a near copy) so both,
and ``layers-mcp``, share one implementation. ``load`` accepts Layers.json, an Ossie
model (``*.ossie.json`` / ``*.ossie.yaml``) or an OKF bundle folder holding one.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from layers_json import ossie

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MAX_SEARCH_COLUMNS_PER_LAYER = 5
_MAX_VALUE_PREVIEW = 12
_MAX_HINT_PREVIEW_CHARS = 180
_HINT_PREVIEW_COUNT = 2
_CANDIDATE_PREVIEW_COUNT = 5
_DEFAULT_SEARCH_LIMIT = 10
_MAX_SEARCH_LIMIT = 50
# When a column scores ONLY via hints (no name/alias/keyval/values hit), surface a
# hint preview to explain the match.
_HINT_OVERRIDE_FIELDS = frozenset({"column_name", "column_alias", "keyval", "values"})


def _norm(value: Any) -> str:
    """Normalize strings for forgiving catalog lookup (ASCII identifiers only)."""
    text = str(value or "").lower()
    return " ".join(_TOKEN_RE.findall(text.replace("_", " ")))


def _tokens(value: str) -> list[str]:
    return _TOKEN_RE.findall(value.lower().replace("_", " "))


def _score_norm(query: str, terms: list[str], haystack: str, *, weight: int) -> int:
    """Score a pre-normalized haystack against a pre-normalized query."""
    if not haystack:
        return 0
    if query == haystack:
        return 10 * weight
    if query and query in haystack:
        return 6 * weight
    hits = 0
    for term in terms:
        if term in haystack:
            hits += 1
    if terms and hits == len(terms):
        return 4 * weight
    return hits * weight


def _value_preview(values: Any, *, limit: int = _MAX_VALUE_PREVIEW) -> list[Any]:
    if isinstance(values, dict):
        items = list(values.items())
        try:
            items.sort(key=lambda kv: -kv[1])
        except TypeError:
            pass
        return [k for k, _ in items[:limit]]
    if isinstance(values, list):
        return values[:limit]
    return []


def _truncate(value: str, *, limit: int = _MAX_HINT_PREVIEW_CHARS) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 3].rstrip() + "..."


def _project_column(
    column: dict[str, Any], *, detailed: bool, include_hints: bool = False
) -> dict[str, Any]:
    if detailed:
        keys = (
            "name",
            "alias",
            "dtype",
            "utype",
            "distinct_count",
            "minmax",
            "keyval",
            "hints",
            "values",
        )
        return {key: column[key] for key in keys if key in column}

    out: dict[str, Any] = {
        "name": column.get("name"),
        "alias": column.get("alias"),
        "dtype": column.get("dtype"),
    }
    if "distinct_count" in column:
        out["distinct_count"] = column.get("distinct_count")
    keyval = column.get("keyval")
    if isinstance(keyval, dict) and keyval:
        out["keyval_values"] = _value_preview(keyval)
    minmax = column.get("minmax")
    if isinstance(minmax, list) and minmax:
        out["minmax"] = minmax
    hints = column.get("hints")
    if include_hints and isinstance(hints, list) and hints:
        out["hint_preview"] = [
            _truncate(h) for h in hints[:_HINT_PREVIEW_COUNT] if isinstance(h, str)
        ]
    return {k: v for k, v in out.items() if v not in (None, [], {})}


def _table_name(layer: dict[str, Any]) -> str:
    return (layer.get("name") or "").replace(" ", "_")


def _layer_summary(layer: dict[str, Any], *, include_sql: bool = True) -> dict[str, Any]:
    uri = layer.get("uri") or layer.get("url")
    is_service = bool(uri) and not layer.get("table_name")

    out: dict[str, Any] = {
        "name": layer.get("name"),
        "alias": layer.get("alias"),
        "source": "service" if is_service else "database",
    }

    if is_service:
        out["uri"] = uri
        stype = layer.get("stype")
        if stype:
            out["geometry_type"] = stype
    else:
        out["table_name"] = layer.get("table_name") or _table_name(layer)
        out["qualified_name"] = layer.get("qualified_name")
        out["row_count"] = layer.get("row_count")
        geometry_column = layer.get("geometry_column")
        if isinstance(geometry_column, dict):
            if include_sql:
                out["geometry_column"] = geometry_column
            elif geometry_column.get("stype"):
                out["geometry_type"] = geometry_column.get("stype")
        if include_sql:
            out["select_skeleton"] = layer.get("select_skeleton")
            hints = layer.get("hints")
            if isinstance(hints, list) and hints:
                out["hints"] = hints
    return {k: v for k, v in out.items() if v not in (None, [], {})}


# Normalized layer/column records are plain dicts. A column carries the keys
# {raw, name, alias, hints, keyval_keys, values}; a layer carries
# {raw, name, alias, table, hints, columns}. "name"/"alias"/etc. hold the
# pre-normalized (via _norm) lookup text; "raw" points back at the source dict.
_NormColumn = dict[str, Any]
_NormLayer = dict[str, Any]


def _column_match_score(query: str, terms: list[str], column: _NormColumn) -> tuple[int, list[str]]:
    score = 0
    matched: list[str] = []
    for field_label, haystack, weight in (
        ("column_name", column["name"], 8),
        ("column_alias", column["alias"], 7),
    ):
        field_score = _score_norm(query, terms, haystack, weight=weight)
        if field_score:
            score += field_score
            matched.append(field_label)

    hint_score = _score_norm(query, terms, column["hints"], weight=2)
    if hint_score:
        score += hint_score
        matched.append("hints")

    if column["keyval_keys"]:
        keyval_score = _score_norm(query, terms, column["keyval_keys"], weight=5)
        if keyval_score:
            score += keyval_score
            matched.append("keyval")

    if column["values"]:
        values_score = _score_norm(query, terms, column["values"], weight=3)
        if values_score:
            score += values_score
            matched.append("values")

    return score, matched


class LayerCatalog:
    """In-memory lookup over a Layers.json-shaped dict.

    ``load`` builds that dict from Layers.json as is, or from an Ossie model with
    the facts nanomap used to compute at startup (``row_count``,
    ``geometry_column``, ``distinct_count``) already filled in.
    """

    def __init__(self, data: dict[str, Any]) -> None:
        dialect = data.get("dialect") if isinstance(data.get("dialect"), str) else None
        layers: list[_NormLayer] = []
        for layer in data.get("layers") or []:
            if isinstance(layer, dict):
                layers.append(self._build_norm_layer(layer))
        self._dialect = dialect
        self._layers = layers

    @staticmethod
    def _build_norm_layer(layer: dict[str, Any]) -> _NormLayer:
        hint_text = " ".join(h for h in layer.get("hints") or [] if isinstance(h, str))
        columns: list[_NormColumn] = []
        for column in layer.get("columns") or []:
            if isinstance(column, dict):
                columns.append(LayerCatalog._build_norm_column(column))
        return {
            "raw": layer,
            "name": _norm(layer.get("name")),
            "alias": _norm(layer.get("alias")),
            "table": _norm(layer.get("table_name") or _table_name(layer)),
            "hints": _norm(hint_text),
            "columns": columns,
        }

    @staticmethod
    def _build_norm_column(column: dict[str, Any]) -> _NormColumn:
        hint_text = " ".join(h for h in column.get("hints") or [] if isinstance(h, str))
        keyval = column.get("keyval")
        keyval_text = " ".join(str(k) for k in keyval.keys()) if isinstance(keyval, dict) else ""
        values = column.get("values")
        values_text = " ".join(str(v) for v in values) if isinstance(values, list) else ""
        return {
            "raw": column,
            "name": _norm(column.get("name")),
            "alias": _norm(column.get("alias")),
            "hints": _norm(hint_text),
            "keyval_keys": _norm(keyval_text),
            "values": _norm(values_text),
        }

    def search(self, query: str, *, limit: int | None = None) -> dict[str, Any]:
        query_norm = _norm(query)
        query_terms = _tokens(query)
        if not query_norm:
            return {"query": query, "matches": []}

        matches: list[dict[str, Any]] = []
        for nl in self._layers:
            layer_score = 0
            layer_matched: list[str] = []
            for field_label, haystack, weight in (
                ("layer_name", nl["name"], 10),
                ("layer_alias", nl["alias"], 8),
                ("table_name", nl["table"], 10),
            ):
                field_score = _score_norm(query_norm, query_terms, haystack, weight=weight)
                if field_score:
                    layer_score += field_score
                    layer_matched.append(field_label)

            hint_score = _score_norm(query_norm, query_terms, nl["hints"], weight=2)
            if hint_score:
                layer_score += hint_score
                layer_matched.append("layer_hints")

            column_hits: list[tuple[int, _NormColumn, list[str]]] = []
            for nc in nl["columns"]:
                col_score, matched_fields = _column_match_score(query_norm, query_terms, nc)
                if col_score:
                    column_hits.append((col_score, nc, matched_fields))

            if not layer_score and not column_hits:
                continue

            column_hits.sort(key=lambda item: (-item[0], str(item[1]["raw"].get("name") or "")))
            score = layer_score + sum(
                item[0] for item in column_hits[:_MAX_SEARCH_COLUMNS_PER_LAYER]
            )
            result = _layer_summary(nl["raw"], include_sql=False)
            result["score"] = score
            if layer_matched:
                result["matched_fields"] = layer_matched
            if column_hits:
                columns: list[dict[str, Any]] = []
                for col_score, nc, matched_fields in column_hits[:_MAX_SEARCH_COLUMNS_PER_LAYER]:
                    include_hints = "hints" in matched_fields and _HINT_OVERRIDE_FIELDS.isdisjoint(
                        matched_fields
                    )
                    columns.append(
                        {
                            **_project_column(
                                nc["raw"], detailed=False, include_hints=include_hints
                            ),
                            "score": col_score,
                            "matched_fields": matched_fields,
                        }
                    )
                result["columns"] = columns
            matches.append(result)

        matches.sort(key=lambda item: (-int(item.get("score") or 0), str(item.get("name") or "")))
        effective_limit = limit if isinstance(limit, int) and limit > 0 else _DEFAULT_SEARCH_LIMIT
        return {
            "query": query,
            "dialect": self._dialect,
            "matches": matches[: min(effective_limit, _MAX_SEARCH_LIMIT)],
        }

    def get_layer(self, layer_name: str, *, columns: list[str] | None = None) -> dict[str, Any]:
        layer, candidates = self._resolve_layer(self._layers, layer_name)
        if layer is None:
            return {
                "error": f"layer not found: {layer_name}",
                "candidates": candidates,
            }

        out = _layer_summary(layer["raw"])
        out["dialect"] = self._dialect
        if not columns:
            out["column_count"] = len(layer["columns"])
            out["columns"] = [
                _project_column(nc["raw"], detailed=False, include_hints=True)
                for nc in layer["columns"]
            ]
            return out

        resolved_columns: list[dict[str, Any]] = []
        missing: list[str] = []
        for wanted in columns:
            nc = self._resolve_column(layer["columns"], wanted)
            if nc is None:
                missing.append(wanted)
            else:
                resolved_columns.append(_project_column(nc["raw"], detailed=True))
        out["columns"] = resolved_columns
        if missing:
            out["unmatched_columns"] = missing
        return out

    @staticmethod
    def _resolve_layer(
        layers: list[_NormLayer], layer_name: str
    ) -> tuple[_NormLayer | None, list[dict[str, Any]]]:
        wanted = _norm(layer_name)
        for nl in layers:
            if wanted and wanted in (nl["name"], nl["table"], nl["alias"]):
                return nl, []
        terms = _tokens(layer_name)
        candidates: list[tuple[int, _NormLayer]] = []
        for nl in layers:
            score = (
                _score_norm(wanted, terms, nl["name"], weight=10)
                + _score_norm(wanted, terms, nl["table"], weight=10)
                + _score_norm(wanted, terms, nl["alias"], weight=8)
            )
            if score:
                candidates.append((score, nl))
        if not candidates:
            return None, []
        candidates.sort(key=lambda item: (-item[0], str(item[1]["raw"].get("name") or "")))
        compact = [
            {
                "name": nl["raw"].get("name"),
                "alias": nl["raw"].get("alias"),
                "table_name": nl["raw"].get("table_name"),
            }
            for _, nl in candidates[:_CANDIDATE_PREVIEW_COUNT]
        ]
        top_score = candidates[0][0]
        runner_up = candidates[1][0] if len(candidates) > 1 else 0
        # Clear winner: return it. Ambiguous tie: surface candidates so the agent disambiguates.
        if top_score > runner_up:
            return candidates[0][1], []
        return None, compact

    @staticmethod
    def _resolve_column(columns: list[_NormColumn], column_name: str) -> _NormColumn | None:
        wanted = _norm(column_name)
        for nc in columns:
            if wanted and (nc["name"] == wanted or nc["alias"] == wanted):
                return nc
        terms = _tokens(column_name)
        scored: list[tuple[int, _NormColumn]] = []
        for nc in columns:
            score = _score_norm(wanted, terms, nc["name"], weight=8) + _score_norm(
                wanted, terms, nc["alias"], weight=7
            )
            if score:
                scored.append((score, nc))
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], str(item[1]["raw"].get("name") or "")))
        return scored[0][1]


def layers_from_model(model: dict[str, Any]) -> dict[str, Any]:
    """The Layers.json view of ``model``, plus the facts the model observed."""
    view = ossie.model_to_layers(model)
    datasets = {ds["name"]: ds for ds in model["datasets"]}
    for layer in view["layers"]:
        ds = datasets[layer["name"]]
        layer["qualified_name"] = ds["source"]
        geo = ossie._ext(ds, ossie.GEO) or {}
        if "row_count" in geo:
            layer["row_count"] = geo["row_count"]
        fields = {f["name"]: f for f in ds.get("fields", [])}
        geometry = next((f for f in fields.values() if f.get("datatype") == "Geometry"), None)
        if geometry is not None:
            spatial = geometry["dimension"]["spatial"]
            layer["geometry_column"] = {"name": geometry["name"], "stype": layer["stype"]} | (
                {"srid": spatial["srid"]} if "srid" in spatial else {}
            )
        for column in layer["columns"]:
            stats = (ossie._ext(fields[column["name"]], ossie.GEO) or {}).get("stats") or {}
            if "approx_distinct" in stats:
                column["distinct_count"] = stats["approx_distinct"]
    return view


def _model_file(folder: Path) -> Path | None:
    found = sorted(folder.glob("*.ossie.json")) + sorted(folder.glob("*.ossie.y*ml"))
    return found[0] if found else None


def load(path: str | Path) -> tuple[LayerCatalog, dict[str, Any] | None]:
    """``(catalog, model)`` for a Layers.json, a model file or a folder holding either.

    ``model`` is None for a plain Layers.json. A folder prefers the model.
    """
    path = Path(path).expanduser()
    if path.is_dir():
        path = _model_file(path) or path / "Layers.json"
    text = path.read_text(encoding="utf-8")
    if path.name.endswith((".ossie.yaml", ".ossie.yml")):
        import yaml  # the model extra

        model = yaml.safe_load(text)
    elif path.name.endswith(".ossie.json"):
        model = json.loads(text)
    else:
        return LayerCatalog(json.loads(text)), None
    return LayerCatalog(layers_from_model(model)), model
