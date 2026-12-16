"""Bounded chat transports for the scheduling agent."""

import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, replace

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool


class LLMError(RuntimeError):
    """The configured model endpoint could not produce a valid chat response."""


@dataclass(frozen=True)
class OllamaChat:
    endpoint: str
    model: str
    timeout: int
    tools: tuple = ()

    def bind_tools(self, tools):
        return replace(self, tools=tuple(convert_to_openai_tool(item) for item in tools))

    def invoke(self, messages):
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
                "num_predict": 160 if len(self.tools) == 1 else 384,
                "num_thread": 2,
            },
        }
        request = urllib.request.Request(
            f"{self.endpoint}/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)["message"]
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
