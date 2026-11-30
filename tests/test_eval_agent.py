import importlib.util
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

spec = importlib.util.spec_from_file_location(
    "eval_agent", Path(__file__).resolve().parent.parent / "scripts/eval_agent.py"
)
assert spec and spec.loader
eval_agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eval_agent)


@pytest.fixture
def con():
    c = duckdb.connect()
    try:
        c.execute("INSTALL spatial; LOAD spatial")
    except duckdb.Error as exc:  # offline without a cached extension
        pytest.skip(f"spatial extension unavailable: {exc}")
    # Wells at the pipeline (1), ~1.1 km east (2) and ~11 km east (3); lat 56, lon 3.
    c.execute("CREATE TABLE Wells (OBJECTID INT, content_type INT, geometry GEOMETRY)")
    c.execute("""INSERT INTO Wells VALUES
        (1, 7, ST_Point(3.0, 56.0)), (2, 7, ST_Point(3.018, 56.0)),
        (3, 7, ST_Point(3.18, 56.0)), (4, 1, ST_Point(3.0, 56.0))""")
    c.execute("CREATE TABLE Pipelines (OBJECTID INT, PipelinesType INT, geometry GEOMETRY)")
    c.execute("""INSERT INTO Pipelines VALUES
        (10, 2, ST_GeomFromText('LINESTRING(3.0 55.9, 3.0 56.1)')),
        (11, 3, ST_GeomFromText('LINESTRING(3.18 55.9, 3.18 56.1)'))""")
    return c


def meta(relation, where_o="PipelinesType = 2"):
    return {
        "layers": ["Wells", "Pipelines"],
        "where": ["content_type = 7", where_o],
        "relations": [relation],
    }


def test_within_distance_uses_metres_and_the_other_layers_filter(con):
    assert eval_agent.ids(con, eval_agent.gold_sql(meta("withinDistance 2 kilometers"))) == {1, 2}
    assert eval_agent.ids(con, eval_agent.gold_sql(meta("withinDistance 500 meters"))) == {1}
    # Without the filter on Pipelines, well 3 sits on pipeline 11.
    assert eval_agent.ids(con, eval_agent.gold_sql(meta("withinDistance 500 meters", ""))) == {1, 3}


def test_not_within_distance_is_no_matching_feature_near(con):
    assert eval_agent.ids(con, eval_agent.gold_sql(meta("notWithinDistance 2 kilometers"))) == {3}


def test_one_layer_question_is_its_filter(con):
    one = {"layers": ["Wells"], "where": ["content_type = 7"], "relations": []}
    assert eval_agent.ids(con, eval_agent.gold_sql(one)) == {1, 2, 3}


def test_parse_takes_tokens_tools_and_last_sql_block():
    events = [
        {"type": "message_start", "message": {"role": "system", "content": ""}},
        {"type": "tool_execution_start", "toolName": "bash"},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "usage": {"totalTokens": 5},
                "content": [{"type": "text", "text": "```sql\nSELECT 1\n```"}],
            },
        },
        {"type": "tool_execution_start", "toolName": "mcp__northsea__layer_search"},
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "usage": {"totalTokens": 7},
                "content": [{"type": "text", "text": "x ```SQL\nSELECT 2;\n```"}],
            },
        },
    ]
    got = eval_agent.parse(events)
    assert got == {
        "tokens": 12,
        "tools": ["bash", "mcp__northsea__layer_search"],
        "sql": "SELECT 2;",
        "mcp_declared": False,
        "api_error": None,
    }


def test_a_provider_error_is_not_scored(con):
    got = {"sql": "SELECT 1", "api_error": "azure-gw API error (400)"}
    assert eval_agent.score(con, got, [1])["error"] == "api error"


def test_provider_errors_leave_the_accuracy_denominator():
    ok = {
        "arm": "B",
        "exact": True,
        "jaccard": 1.0,
        "tokens": 10,
        "tools": [],
        "mcp_declared": True,
        "error": None,
        "api_error": None,
    }
    failed = ok | {"exact": False, "jaccard": 0.0, "error": "api error", "api_error": "400"}
    got = eval_agent.summarize([ok, failed])["B"]
    assert (got["n"], got["exact"], got["mean_jaccard"], got["api_errors"]) == (1, 1, 1.0, 1)
