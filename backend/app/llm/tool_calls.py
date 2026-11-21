"""Tool-call rounds shared by planning and execution at the model message boundary."""
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import cast

from langchain_core.messages import AIMessage, BaseMessage, RemoveMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool

from app.domain.ids import is_tool_call_id


def repeatable_tool_names(tools: Sequence[BaseTool], repeatable_mcp_tools: Collection[str] = ()) -> set[str]:
    names: set[str] = set()
    for tool in tools:
        metadata = tool.metadata or {}
        if metadata.get("tool_source", "").startswith("mcp:"):
            repeatable = tool.name in repeatable_mcp_tools
        else:
            repeatable = metadata.get("repeatable") is True
        if repeatable:
            names.add(tool.name)
    return names


def _can_pair_tool_calls(request: AIMessage) -> bool:
    call_ids = [call.get("id") for call in request.tool_calls]
    return (not request.invalid_tool_calls and all(is_tool_call_id(call_id) for call_id in call_ids)
            and len(set(call_ids)) == len(call_ids) and all(call["name"] for call in request.tool_calls))


def tool_call_request_error(
    request: AIMessage, *, tools: Sequence[BaseTool], repeatable_tools: Collection[str],
    terminal_tool_name: str, max_calls: int, count_error: str | None = None,
) -> str | None:
    """Check the whole round before dispatch. Individual tool schemas belong to their owners."""
    if not _can_pair_tool_calls(request):
        return "Each tool call needs valid arguments, a name and a non-empty id unique within this round."
    if not 1 <= len(request.tool_calls) <= max_calls:
        return count_error or f"Return between 1 and {max_calls} tool calls per round."
    counts = Counter(call["name"] for call in request.tool_calls)
    unavailable = counts.keys() - {tool.name for tool in tools}
    if unavailable:
        return f"Tool is not available: {', '.join(sorted(unavailable))}"
    if terminal_tool_name in counts and len(request.tool_calls) != 1:
        return f"{terminal_tool_name} must be the only call in its round."
    repeated = {name for name, count in counts.items() if count > 1 and name not in repeatable_tools}
    if repeated:
        return f"Tool may be called only once per round: {', '.join(sorted(repeated))}"
    return None


def repair_tool_call_messages(request: AIMessage, reason: str) -> list[BaseMessage]:
    """Close every identifiable call, or remove the unpairable request from provider history."""
    if not _can_pair_tool_calls(request):
        assert request.id is not None
        return [RemoveMessage(id=request.id)]
    return [ToolMessage(content=reason, tool_call_id=call["id"], name=call["name"], status="error")
            for call in request.tool_calls]


def pair_tool_receipts(
    calls: Iterable[ToolCall], results: Sequence[ToolMessage],
) -> Iterator[tuple[ToolCall, ToolMessage]]:
    """Match this round's returns by provider ID, in the original request order."""
    results_by_id = {result.tool_call_id: result for result in results}
    for call in calls:
        yield call, results_by_id[cast(str, call["id"])]
