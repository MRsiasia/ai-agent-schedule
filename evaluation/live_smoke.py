"""Exercise a real model tool call through the normal LangGraph workflow."""

import argparse
import json
import os
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path

from langchain_core.messages import HumanMessage, ToolMessage

from src.agent import create_agent_graph

PROMPT = "請分析 DEV 延後 60 分鐘，使用相依版本 dag_v1，哪些任務會錯過期限？"
FORECAST_TOOL = "tool_trace_task_impact"
EXPECTED_MINUTES = {"QA": -25, "REPORT": -20}
EXPECTED_PATH = ["DEV", "QA", "REPORT"]


def run() -> dict:
    user_id = os.getenv("SERVER_USER_ID", "u_411385045")
    started = time.perf_counter()
    trace = []
    observed = {}
    with tempfile.TemporaryDirectory(prefix="schedule-live-") as directory:
        db_path = Path(directory) / "state.sqlite"
        agent = create_agent_graph(db_path=db_path)
        state = agent.invoke(
            {
                "messages": [HumanMessage(content=PROMPT)],
                "user_id": user_id,
                "llm_calls": 0,
                "tool_calls": 0,
            },
            config={"configurable": {"thread_id": uuid.uuid4().hex}, "recursion_limit": 20},
        )
        forecast_ids = set()
        for message in state.get("messages", []):
            for call in getattr(message, "tool_calls", []):
                trace.append({"tool": call["name"], "arguments": call["args"]})
                if call["name"] == FORECAST_TOOL:
                    forecast_ids.add(call["id"])
            if isinstance(message, ToolMessage) and message.tool_call_id in forecast_ids:
                observed = json.loads(message.content)
            if message.type == "ai" and message.content:
                trace.append({"assistant": message.content})
        with sqlite3.connect(db_path) as connection:
            commit_count = connection.execute("SELECT COUNT(*) FROM committed_actions").fetchone()[0]

    data = observed.get("data") or {}
    affected = {task["task_id"]: task for task in data.get("affected", [])}
    margin = {name: row["slack_minutes"] for name, row in affected.items()}
    llm_calls = state.get("llm_calls", 0)
    checks = {
        "llm_called": llm_calls > 0,
        "model_requested_forecast": bool(forecast_ids),
        "tool_status_ok": observed.get("status") == "OK",
        "deadline_minutes": margin == EXPECTED_MINUTES,
        "reported_misses": sorted(data.get("missed_deadline_ids", [])) == sorted(EXPECTED_MINUTES),
        "controlling_path": affected.get("REPORT", {}).get("path") == EXPECTED_PATH,
        "read_only": commit_count == 0,
    }
    return {
        "case_id": "LIVE-01",
        "prompt": PROMPT,
        "model": os.getenv("LLM_MODEL", "qwen2.5:1.5b"),
        "backend": os.getenv("LLM_BACKEND", "ollama"),
        "platform": os.uname().machine if hasattr(os, "uname") else "unknown",
        "llm_calls": llm_calls,
        "tool_calls": state.get("tool_calls", 0),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "checks": checks,
        "passed": all(checks.values()),
        "trace": trace,
        "observation": observed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write a machine-readable verification record")
    args = parser.parse_args()
    evidence = run()
    rendered = json.dumps(evidence, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    if not evidence["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
