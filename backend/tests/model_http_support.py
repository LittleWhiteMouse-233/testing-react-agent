"""Native Responses API replies for tests that exercise the real SDK transport."""

import httpx


def responses_tool_reply(model: str, name: str, call_id: str, arguments: str,
                         *, reasoning: dict | None = None) -> httpx.Response:
    output = [reasoning] if reasoning is not None else []
    output.append({"type": "function_call", "id": f"fc_{call_id}", "status": "completed",
                   "call_id": call_id, "name": name, "arguments": arguments})
    return httpx.Response(200, json={
        "id": f"resp_{call_id}", "object": "response", "created_at": 0, "status": "completed",
        "model": model, "output": output,
    })
