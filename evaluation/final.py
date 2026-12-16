"""Run deterministic HW4 acceptance cases against production tools and workflows."""

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from evaluation.run import CASE_FILE, DATA_DIR, ROOT, compare, load_cases, schedule_observations, summarize_impact
from src import agent
from src.db import ScheduleDB
from src.schemas import CommitActionInput, GetContextInput, ScheduleEvent
from src.tools import commit_schedule_action, get_schedule_context

FINAL_CASE_FILE = ROOT / "evaluation/final_cases.json"
FIXTURE_USER = "u_411385045"
COMMIT_PREFIX = "寫入執行結果："
MODE_DESCRIPTIONS = {
    "tool": "直接執行正式 Python 工具",
    "structured_graph": "經正式 LangGraph 結構化入口執行",
    "scripted_graph": "經正式 LangGraph 對話入口執行，模型工具選擇以固定回應替代",
}


class ScriptedToolModel:
    """Supply one precommitted tool selection and no claims about its result."""

    def __init__(self, name, args):
        self.name = name
        self.args = args
        self.calls = 0

    def bind_tools(self, tools):
        if self.name not in {tool.name for tool in tools}:
            raise ValueError(f"{self.name} is not registered")
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.calls > 1:
            return AIMessage(content="工具回應已收到。")
        return AIMessage(content="", tool_calls=[{"name": self.name, "args": self.args, "id": "evaluation-call"}])


class OfflineModel:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        raise RuntimeError("Unexpected model invocation in the offline acceptance suite.")


def _rows(db_path):
    with closing(sqlite3.connect(db_path)) as connection:
        return connection.execute("SELECT count(*) FROM committed_actions").fetchone()[0]


def _config(case_id):
    return {"configurable": {"thread_id": f"hw4-{case_id}"}, "recursion_limit": 20}


def _start(case):
    return {"messages": [HumanMessage(content=case["question"])], "user_id": FIXTURE_USER}


def _calendar(date, db, *, server_user_id=FIXTURE_USER):
    return get_schedule_context(
        GetContextInput(date_range=date, query_type="calendar"),
        server_user_id=server_user_id,
        db=db,
        data_dir=DATA_DIR,
    )


def _status(raw):
    return {"status": raw["status"], "error": (raw.get("error") or {}).get("code")}


def _simulate_graph(case, db_path, model):
    with patch.object(agent, "build_llm", return_value=model):
        graph = agent.create_agent_graph(db_path, data_dir=DATA_DIR)
        result = graph.invoke(_start(case), config=_config(case["id"]))
    return graph, result


def _test_dependency(case, db_path):
    graph = agent.create_agent_graph(db_path, data_dir=(ROOT / case["fixture"]).parent)
    state = graph.invoke({"impact_request": case["request"]}, config=_config(case["id"]))
    raw = state["impact_result"]
    actual = summarize_impact(raw)
    actual.update({
        "truncated": (raw.get("data") or {}).get("truncated_task_ids", []),
        "source_versions": [item["version"] for item in raw.get("evidence", []) if "version" in item],
        "rows": _rows(db_path),
    })
    return actual, raw, state["tool_calls"], 0


def _test_unauthorized(case, db_path):
    request = case["request"]
    db = ScheduleDB(db_path)
    query = _calendar(request["date"], db, server_user_id=request["server_user_id"]).model_dump(mode="json")
    write = commit_schedule_action(
        CommitActionInput(
            action_payload=ScheduleEvent(**request["event"]), expected_version=request["version"],
            approval_id="outside-approval", idempotency_key="outside-key",
        ),
        server_user_id=request["server_user_id"],
        db=db,
    ).model_dump(mode="json")
    actual = {
        "status": query["status"], "query_error": _status(query)["error"],
        "write_status": write["status"], "write_error": _status(write)["error"],
        "query_disclosed": bool(query.get("data") or query.get("evidence")),
        "write_disclosed": bool(write.get("data") or write.get("evidence")),
        "rows": _rows(db_path),
    }
    return actual, {"query": query, "write": write}, 2, 0


def _test_review(case, db_path):
    request = case["request"]
    db = ScheduleDB(db_path)
    db.ensure_version(FIXTURE_USER, request["version"])
    model = ScriptedToolModel(
        "tool_propose_schedule_commit", {**request["event"], "expected_version": request["version"]},
    )
    graph, state = _simulate_graph(case, db_path, model)
    interrupts = state.get("__interrupt__", ())
    if not interrupts:
        messages = [message.content for message in state.get("messages", [])]
        return {"status": "NO_REVIEW_INTERRUPT", "paused": False}, messages, state.get("tool_calls", 0), model.calls

    review = interrupts[0].value
    proposal = review.get("proposed_event") or {}
    rows_before = _rows(db_path)
    if request.get("version_at_resume"):
        db.bump_version(FIXTURE_USER, request["version_at_resume"])
    resumed = graph.invoke(Command(resume=request["approval"]), config=_config(case["id"]))

    # Use a new repository handle to verify the committed calendar projection.
    reloaded = ScheduleDB(db_path)
    calendar = _calendar(request["event"]["start"][:10], reloaded).model_dump(mode="json")
    rows_after = _rows(db_path)
    version_after = reloaded.get_current_version(FIXTURE_USER)

    messages = [message.content for message in resumed.get("messages", [])]
    receipt = next(
        (json.loads(message.removeprefix(COMMIT_PREFIX)) for message in reversed(messages)
         if isinstance(message, str) and message.startswith(COMMIT_PREFIX)),
        {},
    )
    rejected = any(isinstance(message, str) and "使用者已拒絕寫入行程" in message for message in messages)
    actual = {
        "status": receipt.get("status", "REJECTED" if rejected else "MISSING_RECEIPT"),
        "error": (receipt.get("error") or {}).get("code"),
        "write_status": (receipt.get("data") or {}).get("write_status"),
        "paused": True,
        "proposal_matches": compare(request["event"], proposal) == [],
        "rows_before": rows_before,
        "rows_after": rows_after,
        "visible": any(not compare(request["event"], event) for event in (calendar.get("data") or {}).get("events", [])),
        "version_after": version_after,
        "version_advanced": version_after != request["version"],
    }
    evidence = {"interrupt": review, "decision": resumed.get("approval_decision"), "receipt": receipt, "messages": messages,
                "calendar_after": calendar}
    return actual, evidence, resumed.get("tool_calls", 0), model.calls


def _test_replay(case, db_path):
    request = case["request"]
    db = ScheduleDB(db_path)
    db.ensure_version(FIXTURE_USER, request["version"])
    event = ScheduleEvent(**request["event"])
    db.record_approval(
        approval_id=request["approval_id"], user_id=FIXTURE_USER, expected_version=request["version"],
        payload=event.model_dump(),
    )
    commit = CommitActionInput(
        approval_id=request["approval_id"], action_payload=event, expected_version=request["version"],
        idempotency_key=request["idempotency_key"],
    )
    first = commit_schedule_action(commit, server_user_id=FIXTURE_USER, db=db).model_dump(mode="json")
    version_after_first = db.get_current_version(FIXTURE_USER)
    second = commit_schedule_action(commit, server_user_id=FIXTURE_USER, db=db).model_dump(mode="json")
    version_after_second = db.get_current_version(FIXTURE_USER)

    altered_event = event.model_copy(update={"title": request["altered_title"]})
    tampered_request = commit.model_copy(update={"action_payload": altered_event})
    tampered = commit_schedule_action(
        tampered_request, server_user_id=FIXTURE_USER, db=db,
    ).model_dump(mode="json")

    separate_approval = f"{request['approval_id']}-altered"
    db.record_approval(
        approval_id=separate_approval, user_id=FIXTURE_USER, expected_version=version_after_first,
        payload=altered_event.model_dump(),
    )
    collision_request = tampered_request.model_copy(
        update={"approval_id": separate_approval, "expected_version": version_after_first},
    )
    collision = commit_schedule_action(
        collision_request, server_user_id=FIXTURE_USER, db=db,
    ).model_dump(mode="json")
    saved = db.get_committed_by_key(request["idempotency_key"])

    actual = {
        "status": second["status"],
        "first_write": (first.get("data") or {}).get("write_status"),
        "second_write": (second.get("data") or {}).get("write_status"),
        "event_id": (second.get("data") or {}).get("event_id"),
        "altered_approval_error": _status(tampered)["error"],
        "idempotency_conflict": _status(collision)["error"],
        "rows": _rows(db_path),
        "version_unchanged_on_replay": version_after_second == version_after_first,
        "original_title_preserved": bool(saved and json.loads(saved["payload_json"])["title"] == event.title),
    }
    evidence = {
        "first": first, "second": second, "altered_approval": tampered, "idempotency_conflict": collision,
        "version_after_first": version_after_first, "version_after_second": version_after_second,
        "stored_event": json.loads(saved["payload_json"]) if saved else None,
    }
    return actual, evidence, 4, 0


def _test_empty_calendar(case, db_path):
    model = ScriptedToolModel(
        "tool_get_schedule_context", {"date_range": case["request"]["date"], "query_type": "calendar"},
    )
    _, state = _simulate_graph(case, db_path, model)
    raw = next(json.loads(message.content) for message in state.get("messages", []) if isinstance(message, ToolMessage))
    calendar = next((entry for entry in raw["evidence"] if entry["source"] == "calendar.json"), {})
    actual = {
        **_status(raw),
        "events": (raw.get("data") or {}).get("events"),
        "source": calendar.get("source"),
        "count": calendar.get("matched_count"),
        "rows": _rows(db_path),
    }
    return actual, raw, state.get("tool_calls", 0), model.calls


def _verify(case, db_path, route_minutes):
    group = case["group"]
    if group == "schedule":
        actual, raw = schedule_observations(case, route_minutes)
        return actual, raw, len(raw), 0

    scenario = case.get("scenario", "dependency")
    runner = {
        "dependency": _test_dependency,
        "unauthorized": _test_unauthorized,
        "review": _test_review,
        "replay": _test_replay,
        "empty_calendar": _test_empty_calendar,
    }[scenario]
    return runner(case, db_path)


def _execution_mode(case):
    if case["group"] == "dependency":
        return "structured_graph"
    if case.get("scenario") in {"review", "empty_calendar"}:
        return "scripted_graph"
    return "tool"


def _run_case(case, db_path, route_minutes, repetition):
    started = time.perf_counter()
    try:
        actual, evidence, tool_calls, simulated_calls = _verify(case, db_path, route_minutes)
        differences = compare(case["expected"], actual)
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, sqlite3.Error, StopIteration) as exc:
        actual, evidence, tool_calls, simulated_calls = {"status": "SUITE_ERROR"}, {}, 0, 0
        differences = [f"{type(exc).__name__}: {exc}"]

    return {
        "case_id": case["id"], "group": case["group"], "repeat": repetition, "passed": not differences,
        "mode": _execution_mode(case), "latency_ms": round((time.perf_counter() - started) * 1000, 3),
        "actual_model_requests": 0, "tool_calls": tool_calls, "simulated_model_calls": simulated_calls,
        "input": case.get("request", {"existing": case.get("existing"), "options": case.get("options")}),
        "expected": case["expected"], "actual": actual, "differences": differences, "evidence": evidence,
    }


def _performance(records):
    latencies = sorted(row["latency_ms"] for row in records)
    return {
        "median_ms": round(statistics.median(latencies), 3),
        "p95_ms": latencies[math.ceil(len(latencies) * 0.95) - 1],
        "min_ms": latencies[0], "max_ms": latencies[-1],
    }


def _summarize(records, cases, repeats, input_hashes):
    groups = sorted({row["group"] for row in records})
    by_group = {}
    for group in groups:
        selected = [row for row in records if row["group"] == group]
        by_group[group] = {"passed": sum(row["passed"] for row in selected), "runs": len(selected),
                           "latency": _performance(selected)}

    by_case = {}
    for case in cases:
        selected = [row for row in records if row["case_id"] == case["id"]]
        by_case[case["id"]] = {"title": case["title"], "passed": sum(row["passed"] for row in selected),
                               "runs": len(selected), "observed": dict(sorted(Counter(row["actual"]["status"] for row in selected).items()))}
    return {
        "case_count": len(cases),
        "repeats": repeats,
        "pass_count": sum(row["passed"] for row in records),
        "run_count": len(records),
        "recorded_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": {"os": platform.system(), "architecture": platform.machine(), "python": platform.python_version()},
        "mode_descriptions": MODE_DESCRIPTIONS,
        "modes": dict(sorted(Counter(row["mode"] for row in records).items())),
        "actual_model_requests": sum(row["actual_model_requests"] for row in records),
        "tool_calls": sum(row["tool_calls"] for row in records),
        "simulated_model_calls": sum(row["simulated_model_calls"] for row in records),
        "latency": _performance(records),
        "groups": by_group,
        "cases": by_case,
        "input_sha256": input_hashes,
    }


def _save_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run(repeats, out):
    cases = load_cases() + json.loads(FINAL_CASE_FILE.read_text(encoding="utf-8"))
    if [case["id"] for case in cases] != [f"T{number:02}" for number in range(1, 21)]:
        raise ValueError("Evaluation requires exactly T01–T20 in order.")
    travel = json.loads((DATA_DIR / "travel_matrix.json").read_text(encoding="utf-8"))
    route_minutes = {route["rule_id"]: route["base_minutes"] for route in travel["routes"]}
    input_paths = [CASE_FILE, FINAL_CASE_FILE, *DATA_DIR.iterdir(),
                   *(ROOT / case["fixture"] for case in cases if "fixture" in case)]
    input_hashes = {
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(set(input_paths)) if path.is_file()
    }
    out.mkdir(parents=True, exist_ok=True)
    _save_json(out / "dataset.json", cases)

    records = []
    with (
        tempfile.TemporaryDirectory(prefix="hw4-acceptance-") as temp,
        patch.dict(os.environ, {"SERVER_USER_ID": FIXTURE_USER}),
        patch.object(agent, "build_llm", return_value=OfflineModel()),
        (out / "results.jsonl").open("w", encoding="utf-8") as raw_log,
    ):
        fixtures = Path(temp)
        for repetition in range(1, repeats + 1):
            for case in cases:
                record = _run_case(case, fixtures / f"{repetition}-{case['id']}.db", route_minutes, repetition)
                records.append(record)
                raw_log.write(json.dumps(record, ensure_ascii=False) + "\n")

    with (out / "results.csv").open("w", encoding="utf-8", newline="") as sheet:
        headers = ["case_id", "group", "repeat", "mode", "passed", "expected_status", "observed_status",
                   "latency_ms", "tool_calls", "simulated_model_calls", "actual_model_requests"]
        writer = csv.DictWriter(sheet, fieldnames=headers, lineterminator="\n")
        writer.writeheader()
        for row in records:
            statuses = {"expected_status": row["expected"]["status"], "observed_status": row["actual"]["status"]}
            writer.writerow({key: (statuses | row)[key] for key in headers})

    summary = _summarize(records, cases, repeats, input_hashes)
    _save_json(out / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3, help="每個案例重複次數（預設 3）")
    parser.add_argument("--output", type=Path, default=Path("storage/evaluation/hw4"), help="證據輸出資料夾")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats 必須至少為 1")
    summary = run(args.repeats, args.output)
    print(f"HW4：{summary['pass_count']}/{summary['run_count']} 通過（{summary['case_count']} 案，每案 {args.repeats} 次）")
    print(f"證據：{args.output}")
    if summary["pass_count"] != summary["run_count"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
