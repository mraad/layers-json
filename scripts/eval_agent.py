#!/usr/bin/env python3
"""Ask a pi agent FELN questions against NorthSea.ddb, three ways, and score its SQL.

    uv run python scripts/eval_agent.py --layers A/Layers.json --bundle C/ --ddb NorthSea.ddb \
        --feln FELN.json --out smoke-out/eval [-n 30] [--arms A,B,C] [--jobs 6] [--limit N]

Arms (same model, same prompt, same question set):
  A  Layers.json only        --no-skills --no-mcp, tools read,bash
  B  bundle + skill + MCP    the bundle's skill, ``layers-mcp <bundle>``, tools read,bash,mcp__northsea__*
  C  bundle + skill, no MCP  the bundle's skill, --no-mcp, tools read,bash

Questions: seed 7; 1/3 one-layer, the rest two-layer, an equal share per relation type.
Questions whose gold answer is empty are skipped (an empty answer would match them).
Gold: the first layer is the answer. Its ``where`` holds, and some (``notWithinDistance``:
no) feature of the second layer with its own ``where`` meets the relation. Distances in
EPSG:3035 (``always_xy``). Score: the OBJECTID set the agent's final SQL returns.
Writes ``<out>/<arm>/<qid>.jsonl`` (pi events), ``results.jsonl`` and ``summary.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import duckdb

MODEL = "azure-gw/gpt-5.6-sol-2026-07-09"
METRES = {"meters": 1.0, "kilometers": 1000.0, "miles": 1609.344, "feet": 0.3048}
PREDICATE = {"intersects": "ST_Intersects", "contains": "ST_Contains", "within": "ST_Within"}
RELATIONS = ["withinDistance", "notWithinDistance", "intersects", "contains", "within"]
# No --no-extensions: it also drops pi's built-in MCP. --tools limits every arm instead.
BASE = ["-p", "--mode", "json", "--no-session", "-nc", "--model", MODEL]
PROMPT = """{catalog}
The database is NorthSea.ddb in this folder (DuckDB, spatial extension; `duckdb -readonly NorthSea.ddb`).

Question: {text}

Answer with one SQL query on NorthSea.ddb that returns the OBJECTID of every matching feature
of the layer the question asks for. Run it before you answer. End with the query in a ```sql block."""
CATALOG = {
    "A": "Layers.json in this folder describes the database.",
    "B": "This folder is a knowledge bundle that describes the database.",
    "C": "This folder is a knowledge bundle that describes the database.",
}


def _geom(alias: str) -> str:
    return f"ST_Transform({alias}.geometry, 'EPSG:4326', 'EPSG:3035', always_xy := true)"


def gold_sql(meta: dict) -> str:
    """The SQL whose OBJECTIDs answer a FELN question (first layer only, first relation only)."""
    layers, where = meta["layers"], [w or "TRUE" for w in meta["where"]]
    sql = f"SELECT t.OBJECTID FROM {layers[0]} t WHERE ({where[0]})"
    if len(layers) == 1:
        return sql
    kind, *rest = meta["relations"][0].split()
    if kind in PREDICATE:
        test, negate = f"{PREDICATE[kind]}({_geom('t')}, {_geom('o')})", False
    else:
        test = f"ST_DWithin({_geom('t')}, {_geom('o')}, {float(rest[0]) * METRES[rest[1]]})"
        negate = kind == "notWithinDistance"
    exists = f"EXISTS (SELECT 1 FROM {layers[1]} o WHERE ({where[1]}) AND {test})"
    return f"{sql} AND {'NOT ' if negate else ''}{exists}"


def ids(con: duckdb.DuckDBPyConnection, sql: str) -> set:
    return {row[0] for row in con.execute(sql).fetchall()}


def sample(feln: list[dict], con, n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    order = list(range(len(feln)))
    rng.shuffle(order)
    one, per = n // 3, (n - n // 3) // len(RELATIONS)
    want = {None: one} | dict.fromkeys(RELATIONS, per)
    picked = []
    for i in order:
        meta = feln[i]["meta"]
        key = None if len(meta["layers"]) == 1 else meta["relations"][0].split()[0]
        if len(meta["layers"]) > 2 or not want.get(key):
            continue
        gold = ids(con, gold_sql(meta))
        if gold:
            want[key] -= 1
            picked.append(
                {"qid": f"q{i:04d}", "text": feln[i]["text"], "meta": meta, "gold": sorted(gold)}
            )
        if not any(want.values()):
            break
    return picked


def fingerprint(layers: Path, bundle: Path) -> dict[str, str]:
    """SHA-256 of the Layers.json and of every bundle file, by relative path."""
    files = {"Layers.json": layers} | {
        f"bundle/{f.relative_to(bundle)}": f for f in sorted(bundle.rglob("*")) if f.is_file()
    }
    return {name: hashlib.sha256(f.read_bytes()).hexdigest() for name, f in files.items()}


def setup_arms(
    out: Path, layers: Path, bundle: Path, ddb: Path
) -> dict[str, tuple[Path, list[str]]]:
    """One folder per arm holding only its catalog and a link to the database."""
    skill = "references/skills/layers-json"
    mcp = Path(sys.executable).parent / "layers-mcp"
    arms = {}
    for arm in "ABC":
        work = out / arm / "work"
        shutil.rmtree(work, ignore_errors=True)
        if arm == "A":
            work.mkdir(parents=True)
            shutil.copy(layers, work / "Layers.json")
        else:
            shutil.copytree(bundle, work)
        (work / "NorthSea.ddb").symlink_to(ddb.resolve())
        arms[arm] = (
            work,
            {
                "A": ["-na", "--no-skills", "--no-mcp", "--tools", "read,bash"],
                "B": [
                    "-a",
                    "--no-skills",
                    "--skill",
                    skill,
                    "--tools",
                    "read,bash,mcp__northsea__*",
                ],
                "C": ["-na", "--no-skills", "--skill", skill, "--no-mcp", "--tools", "read,bash"],
            }[arm],
        )
    servers = {
        "northsea": {
            "command": str(mcp),
            "args": [str(arms["B"][0].resolve())],
            "exposure": "direct",
        }
    }
    (arms["B"][0] / ".pi").mkdir()
    (arms["B"][0] / ".pi/mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2))
    return arms


def parse(events: list[dict]) -> dict:
    """Tokens, tool names and the final ```sql block from a pi --mode json stream."""
    tokens, tools, text, declared, api_error = 0, [], "", False, None
    for e in events:
        if e.get("type") == "message_start" and e["message"].get("role") == "system":
            declared = "layer_search" in json.dumps(e["message"])
        if e.get("type") == "tool_execution_start":
            tools.append(e["toolName"])
        if e.get("type") == "message_end" and e["message"].get("role") == "assistant":
            tokens += e["message"].get("usage", {}).get("totalTokens", 0)
            if e["message"].get("stopReason") == "error":
                api_error = (e["message"].get("errorMessage") or "error")[:200]
            parts = [c["text"] for c in e["message"]["content"] if c.get("type") == "text"]
            text = "\n".join(parts) or text
    blocks = re.findall(r"```sql\s*(.*?)```", text, re.S | re.I)
    sql = blocks[-1].strip() if blocks else None
    return {
        "tokens": tokens,
        "tools": tools,
        "sql": sql,
        "mcp_declared": declared,
        "api_error": api_error,
    }


def ask(arm: str, work: Path, flags: list[str], q: dict, log: Path, timeout: int) -> dict:
    prompt = PROMPT.format(catalog=CATALOG[arm], text=q["text"])
    timed_out = False
    try:
        # stdin closed: with -p, pi waits for EOF on an inherited pipe and never starts.
        run = subprocess.run(
            ["pi", *BASE, *flags, prompt],
            cwd=work,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        stdout = run.stdout
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
    log.write_text(stdout)
    events = []
    for line in stdout.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return parse(events) | {"timeout": timed_out}


def score(con, got: dict, gold: list) -> dict:
    out = {"exact": False, "jaccard": 0.0, "error": None}
    if got.get("api_error"):  # the provider failed, not the agent: never score it
        out["error"] = "api error"
        return out
    if not got["sql"]:
        out["error"] = "timeout" if got.get("timeout") else "no sql block"
        return out
    try:
        answer = ids(con, got["sql"])
    except Exception as exc:  # the agent's SQL: any failure is a miss
        out["error"] = str(exc).splitlines()[0][:200]
        return out
    union = answer | set(gold)
    out["jaccard"] = len(answer & set(gold)) / len(union) if union else 1.0
    out["exact"] = answer == set(gold)
    out["returned"] = len(answer)
    return out


def summarize(rows: list[dict]) -> dict:
    by = {}
    for arm in sorted({r["arm"] for r in rows}):
        rs = [r for r in rows if r["arm"] == arm]
        scored = [r for r in rs if not r.get("api_error")]  # a provider failure is no answer
        by[arm] = {
            "n": len(scored),
            "exact": sum(r["exact"] for r in scored),
            "mean_jaccard": round(
                statistics.mean(r["jaccard"] for r in scored or [{"jaccard": 0}]), 3
            ),
            "tokens_per_q": round(statistics.mean(r["tokens"] for r in rs)),
            "tool_calls_per_q": round(statistics.mean(len(r["tools"]) for r in rs), 1),
            "mcp_calls": sum(t.startswith("mcp__") or t == "mcp" for r in rs for t in r["tools"]),
            "mcp_declared": sum(r["mcp_declared"] for r in rs),
            "errors": sum(bool(r["error"]) for r in rs),
            "api_errors": sum(bool(r.get("api_error")) for r in rs),
        }
    return by


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--layers", type=Path, required=True)
    p.add_argument("--bundle", type=Path, required=True)
    p.add_argument("--ddb", type=Path, required=True)
    p.add_argument("--feln", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("-n", type=int, default=30)
    p.add_argument("--arms", default="A,B,C")
    p.add_argument("--jobs", type=int, default=6)
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--resume", action="store_true", help="re-ask only api errors and timeouts")
    p.add_argument("--limit", type=int, help="ask only the first N sampled questions (smoke)")
    args = p.parse_args(argv)

    con = duckdb.connect(str(args.ddb), read_only=True)
    con.execute("LOAD spatial")
    questions = sample(json.loads(args.feln.read_text()), con, args.n)
    questions = questions[: args.limit] if args.limit else questions
    args.out.mkdir(parents=True, exist_ok=True)
    # Resume reuses scores only for the same questions asked of the same catalogs.
    snapshots = {"questions.json": questions, "inputs.json": fingerprint(args.layers, args.bundle)}
    for name, now in snapshots.items():
        saved = args.out / name
        if args.resume and (not saved.exists() or json.loads(saved.read_text()) != now):
            raise SystemExit(f"error: {saved} differs from this run; drop --resume")
    for name, now in snapshots.items():
        (args.out / name).write_text(json.dumps(now, indent=1))
    arms = setup_arms(args.out, args.layers, args.bundle, args.ddb)
    jobs = [(a, q) for q in questions for a in args.arms.split(",")]

    def one(job):
        arm, q = job
        work, flags = arms[arm]
        # A provider error (e.g. azure-gw invalid_encrypted_content) is not the agent's answer:
        # ask again, and count only the last attempt's tokens.
        for _ in range(3):
            got = ask(arm, work, flags, q, args.out / arm / f"{q['qid']}.jsonl", args.timeout)
            if not got["api_error"]:
                break
        row = {"arm": arm, "qid": q["qid"], **got}
        with duckdb.connect(str(args.ddb), read_only=True) as c:
            c.execute("LOAD spatial")
            row |= score(c, got, q["gold"])
        print(
            f"{arm} {q['qid']} exact={row['exact']} j={row['jaccard']:.2f} "
            f"tok={row['tokens']} tools={len(row['tools'])} {row['error'] or ''}",
            flush=True,
        )
        return row

    kept = []
    if args.resume and (args.out / "results.jsonl").exists():
        old = [json.loads(line) for line in (args.out / "results.jsonl").read_text().splitlines()]
        wanted = {(a, q["qid"]) for a, q in jobs}
        kept = [
            r
            for r in old
            if (r["arm"], r["qid"]) in wanted
            and not r.get("api_error")
            and r.get("error") != "timeout"
        ]
        done = {(r["arm"], r["qid"]) for r in kept}
        jobs = [(a, q) for a, q in jobs if (a, q["qid"]) not in done]
    rows = list(kept)
    # Each row is written as it completes, so a crash keeps the paid runs for --resume.
    results = args.out / "results.jsonl"
    staged = results.with_suffix(".jsonl.tmp")  # the kept rows replace the old file in one step
    staged.write_text("".join(json.dumps(r) + "\n" for r in kept))
    os.replace(staged, results)
    with results.open("a") as fh, ThreadPoolExecutor(args.jobs) as pool:
        for done_job in as_completed([pool.submit(one, job) for job in jobs]):
            rows.append(done_job.result())
            fh.write(json.dumps(rows[-1]) + "\n")
            fh.flush()
    summary = summarize(rows)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
