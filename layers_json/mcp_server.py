"""``layers-mcp``: the catalog lookup tools as an MCP stdio server (A6, the ``mcp`` extra, mcp 2.x).

    layers-mcp PATH    # Layers.json, NAME.ossie.json, or an OKF bundle folder

Tools: ``layer_search``, ``layer_get`` (``layers_json.search``) and ``describe`` (one
Ossie dataset with its relationships). The server describes the catalog only; running
SQL stays with the database's own server or runtime.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from layers_json import search

MCP_MISSING = "error: layers-mcp needs the mcp extra: uv sync --extra mcp (or layers-json[mcp])"


def build_server(path: Path):
    from mcp.server.mcpserver import MCPServer

    catalog, model = search.load(path)
    server = MCPServer("layers-json")

    @server.tool()
    def layer_search(query: str, limit: int = 10) -> dict[str, Any]:
        """Search layers, tables, columns, aliases, coded values, sample values and hints.

        Results carry 'source': 'database' layers are queried by table_name (or
        qualified_name); 'service' layers are rendered from their uri.
        """
        return catalog.search(query, limit=limit)

    @server.tool()
    def layer_get(layer: str, columns: list[str] | None = None) -> dict[str, Any]:
        """Exact metadata for one layer by name, alias or table_name.

        Without columns, a compact column list; with columns, their full metadata
        (keyval, minmax, hints, values).
        """
        return catalog.get_layer(layer, columns=columns)

    @server.tool()
    def describe(dataset: str) -> dict[str, Any]:
        """One dataset of the Ossie model as written, with the relationships that touch it.

        Needs a model (NAME.ossie.json or a bundle), not a bare Layers.json.
        """
        if model is None:
            return {"error": "describe needs an Ossie model: serve NAME.ossie.json or a bundle"}
        names = [ds["name"] for ds in model["datasets"]]
        wanted = dataset.casefold().replace("_", " ")
        found = next(
            (ds for ds in model["datasets"] if ds["name"].casefold().replace("_", " ") == wanted),
            None,
        )
        if found is None:
            return {"error": f"dataset not found: {dataset}", "datasets": names}
        rels = [r for r in model.get("relationships", []) if found["name"] in (r["from"], r["to"])]
        return {"dataset": found, "relationships": rels}

    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "catalog", type=Path, help="Layers.json, NAME.ossie.json or a bundle folder"
    )
    args = parser.parse_args(argv)
    try:
        server = build_server(args.catalog)
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split(".")[0] == "mcp":
            raise SystemExit(MCP_MISSING) from exc
        raise
    server.run()  # stdio
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
