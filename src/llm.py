"""Bounded chat transports for the scheduling agent."""

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, replace

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool


class LLMError(RuntimeError):
    """The configured model endpoint could not produce a valid chat response."""


IMPACT_TOOL = "tool_trace_task_impact"
IMPACT_FORMAT = {
    "type": "object",
    "properties": {
        "task_id": {"type": ["string", "null"]},
        "delay_minutes": {"type": ["integer", "null"]},
        "dag_version": {"type": "string"},
    },
    "required": ["task_id", "delay_minutes", "dag_version"],
    "additionalProperties": False,
}


def _forecast_format(prompt: str) -> tuple[dict, int]:
    """Constrain model extraction to unambiguous values present in the request."""
    task_ids = re.findall(r"(?<![A-Za-z0-9_-])[A-Z][A-Z0-9_-]{1,63}(?![A-Za-z0-9_-])", prompt)
    delay = re.search(r"(?:延後|延遲|延誤|順延|delay(?:_minutes)?\s*[:=]?)\s*(\d{1,6})(?!\d)", prompt)
    version = re.search(r"\bdag_[a-zA-Z0-9_]+\b", prompt, flags=re.ASCII)
    if len(set(task_ids)) != 1 or delay is None:
        return IMPACT_FORMAT, 90
    args = {
        "task_id": task_ids[0],
        "delay_minutes": int(delay.group(1)),
        "dag_version": version.group() if version else "dag_v1",
    }
    schema = dict(IMPACT_FORMAT)
    schema["properties"] = {key: {"enum": [value]} for key, value in args.items()}
    return schema, 75


@dataclass(frozen=True)
class OllamaChat:
    endpoint: str
    model: str
    timeout: int
    tools: tuple = ()

    def bind_tools(self, tools):
        return replace(self, tools=tuple(convert_to_openai_tool(item) for item in tools))

    def invoke(self, messages):
        forecast = len(self.tools) == 1 and self.tools[0]["function"]["name"] == IMPACT_TOOL
        history = []
        tool_names = {}
        for message in messages:
            role = {"system": "system", "human": "user", "ai": "assistant", "tool": "tool"}[message.type]
            item = {"role": role, "content": message.content}
            if isinstance(message, AIMessage) and message.tool_calls:
                item["tool_calls"] = []
                for call in message.tool_calls:
                    item["tool_calls"].append({
                        "function": {"name": call["name"], "arguments": call["args"]},
                    })
                    tool_names[call["id"]] = call["name"]
            if isinstance(message, ToolMessage):
                item["tool_name"] = message.name or tool_names.get(message.tool_call_id, "")
            history.append(item)

        payload = {
            "model": self.model,
            "messages": history,
            "tools": self.tools,
            "stream": False,
            "options": {
                "temperature": 0,
                "seed": 42,
                "num_ctx": 4096,
                "num_predict": 90 if forecast else 384,
                "num_thread": 2,
            },
        }
        if forecast:
            prompt = next(item["content"] for item in reversed(history) if item["role"] == "user")
            payload["messages"] = [
                {"role": "system", "content": (
                    "Extract task_id and delay_minutes from the user's text. Copy any DAG version, "
                    "otherwise use dag_v1. Use null for missing ID or minutes. JSON only."
                )},
                {"role": "user", "content": prompt},
            ]
            del payload["tools"]
            payload["format"], payload["options"]["num_predict"] = _forecast_format(prompt)
        request = urllib.request.Request(
            f"{self.endpoint}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)["message"]
            if forecast:
                args = json.loads(result["content"])
                task_id, delay, version = (args.get(key) for key in ("task_id", "delay_minutes", "dag_version"))
                # A model must ground each critical field in the request before proposing the read-only tool.
                if (
                    not isinstance(task_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id)
                    or not re.search(rf"(?<![\w-]){re.escape(task_id)}(?![\w-])", prompt, flags=re.ASCII)
                    or type(delay) is not int
                    or not re.search(rf"(?<![\d-]){delay}(?!\d)", prompt)
                    or not isinstance(version, str)
                    or (version != "dag_v1" and version not in prompt)
                ):
                    return AIMessage(content="")
                return AIMessage(content="", tool_calls=[{
                    "name": IMPACT_TOOL, "args": args, "id": str(uuid.uuid4()),
                }])
            calls = [
                {"name": call["function"]["name"], "args": call["function"]["arguments"],
                 "id": str(uuid.uuid4())}
                for call in result.get("tool_calls", [])
            ]
            return AIMessage(content=result.get("content", ""), tool_calls=calls)
        except urllib.error.HTTPError as exc:
            raise LLMError(f"Ollama HTTP {exc.code}") from exc
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LLMError("Ollama 無法連線、逾時或回傳格式錯誤") from exc


def build_llm():
    backend = os.getenv("LLM_BACKEND", "ollama").strip().lower()
    base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "qwen2.5:1.5b")
    timeout = int(os.getenv("LLM_TIMEOUT_SECONDS", "90"))
    if not 1 <= timeout <= 300:
        raise ValueError("LLM_TIMEOUT_SECONDS 須介於 1 到 300 秒")
    if backend == "ollama":
        endpoint = os.getenv("OLLAMA_URL", base_url.removesuffix("/v1")).rstrip("/")
        return OllamaChat(endpoint, model, timeout)
    if backend != "openai":
        raise ValueError("LLM_BACKEND 須為 ollama 或 openai")

    from langchain_openai import ChatOpenAI
    from openai import OpenAIError

    class CompatibleChat(ChatOpenAI):
        def invoke(self, *args, **kwargs):
            try:
                return super().invoke(*args, **kwargs)
            except OpenAIError as exc:
                raise LLMError("相容端點無法連線或回應") from exc

    return CompatibleChat(
        base_url=base_url,
        api_key=os.getenv("LLM_API_KEY", "ollama"),
        model=model,
        temperature=0.0,
        extra_body={"max_tokens": 384},
        timeout=timeout,
        max_retries=0,
    )
