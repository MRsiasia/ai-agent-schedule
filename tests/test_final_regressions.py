import json

from langchain_core.messages import HumanMessage

from src import agent
from src.llm import LLMError
from src.schemas import CheckConstraintsInput, ScheduleEvent
from src.tools import check_schedule_constraints


def event(event_id, start, end):
    return ScheduleEvent(event_id=event_id, title=event_id, start=start, end=end, location="三峽校區")


def test_focus_cap_follows_taipei_midnight():
    result = check_schedule_constraints(CheckConstraintsInput(
        candidate_slots=[event("WORK", "2026-11-20T15:00:00Z", "2026-11-20T17:00:00Z")],
        existing_events=[], max_daily_hours=1,
    ))
    assert result.status == "PASS"
    assert result.data["daily_focus_hours"] == {"2026-11-20": 1.0, "2026-11-21": 1.0}


def test_overlap_includes_non_adjacent_events_and_actual_intersection():
    result = check_schedule_constraints(CheckConstraintsInput(
        candidate_slots=[event("LATE", "2026-11-20T11:00", "2026-11-20T11:30")],
        existing_events=[
            event("OUTER", "2026-11-20T09:00", "2026-11-20T12:00"),
            event("EARLY", "2026-11-20T10:00", "2026-11-20T10:30"),
        ],
    ))
    overlaps = {
        tuple(item["between"]): item["overlap_minutes"]
        for item in result.data["violations"] if item["type"] == "TIME_OVERLAP"
    }
    assert result.status == "FAIL"
    assert overlaps == {("OUTER", "EARLY"): 30, ("OUTER", "LATE"): 30}


def test_model_failure_returns_an_actionable_error(tmp_path, monkeypatch):
    class UnavailableModel:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages):
            raise LLMError("connection refused")

    monkeypatch.setattr(agent, "build_llm", UnavailableModel)
    graph = agent.create_agent_graph(tmp_path / "state.sqlite")
    state = graph.invoke(
        {"messages": [HumanMessage(content="分析 DEV 延後 60 分鐘對依賴任務的影響")]},
        config={"configurable": {"thread_id": "model-unavailable"}},
    )
    assert state["llm_calls"] == 1
    assert not state.get("tool_calls")
    assert json.loads(state["messages"][-1].content)["error"]["code"] == "LLM_UNAVAILABLE"
