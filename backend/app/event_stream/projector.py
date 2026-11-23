"""LangChain Message 到稳定公开 RunMessage 的唯一投影边界。"""

from __future__ import annotations

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.domain.execution import (
    RunAIContentBlock,
    RunAIMessage,
    RunContentBlock,
    RunHumanMessage,
    RunImageArtifactBlock,
    RunInvalidToolCall,
    RunMessage,
    RunReasoningBlock,
    RunSystemMessage,
    RunTextBlock,
    RunToolCall,
    RunToolMessage,
)
from app.domain.resources import ModelProtocol


def project_run_message(message: BaseMessage, *, protocol: ModelProtocol | None = None) -> RunMessage:
    """The only LangChain message to stable public message conversion.

    Image data is deliberately never dumped. Its standard block id is the
    already-persisted Artifact id. Expired image placeholders project to the
    same public image reference, so State retention never changes history.
    """

    if message.id is None:
        raise ValueError("public messages require an id assigned by add_messages")
    if isinstance(message, AIMessage):
        return RunAIMessage(
            message_id=message.id, content=_project_ai_content(message, protocol),
            tool_calls=[RunToolCall(id=call.get("id"), name=call["name"], arguments=call["args"])
                        for call in message.tool_calls],
            invalid_tool_calls=[RunInvalidToolCall(id=call.get("id"), name=call.get("name"),
                                                   arguments=call.get("args"), error=call.get("error"))
                                for call in message.invalid_tool_calls],
        )
    content = _project_content(message)
    if isinstance(message, SystemMessage):
        return RunSystemMessage(message_id=message.id, content=content)
    if isinstance(message, HumanMessage):
        return RunHumanMessage(message_id=message.id, content=content)
    if isinstance(message, ToolMessage):
        return RunToolMessage(
            message_id=message.id, content=content,
            tool_call_id=message.tool_call_id,
            name=message.name,
            status=message.status,
        )
    raise TypeError(f"unsupported LangChain message: {type(message).__name__}")


def _reasoning_parts(parts: object, part_type: str) -> list[str]:
    if not isinstance(parts, list):
        return []
    return [part["text"] for part in parts if isinstance(part, dict) and part.get("type") == part_type
            and isinstance(part.get("text"), str) and part["text"].strip()]


def _project_ai_content(message: AIMessage, protocol: ModelProtocol | None) -> list[RunAIContentBlock]:
    if protocol is None or isinstance(message.content, str):
        return [*_project_content(message)]
    blocks: list[RunAIContentBlock] = []
    for native in message.content:
        block_type = native.get("type") if isinstance(native, dict) else None
        if isinstance(native, dict) and protocol == "responses" and block_type == "reasoning":
            body = _reasoning_parts(native.get("content"), "reasoning_text")
            if body:
                blocks.extend(RunReasoningBlock(type="reasoning_text", text=text) for text in body)
            else:
                blocks.extend(RunReasoningBlock(type="reasoning_summary", text=text)
                              for text in _reasoning_parts(native.get("summary"), "summary_text"))
        elif isinstance(native, dict) and protocol == "messages" and block_type in {"thinking", "redacted_thinking"}:
            thinking = native.get("thinking") if block_type == "thinking" else None
            if isinstance(thinking, str) and thinking.strip():
                blocks.append(RunReasoningBlock(type="reasoning_text", text=thinking))
        else:
            # Let the provider's public content_blocks translator handle ordinary blocks.
            blocks.extend(_project_content(message.model_copy(update={"content": [native]})))
    return blocks


def _project_content(message: BaseMessage) -> list[RunContentBlock]:
    blocks: list[RunContentBlock] = []
    for block in message.content_blocks:
        block_type = block.get("type")
        if block_type == "text":
            artifact_id = (block.get("extras") or {}).get("artifact_id")
            if artifact_id is not None:
                if not isinstance(artifact_id, str) or not artifact_id:
                    raise ValueError("public image placeholders require an Artifact id")
                blocks.append(RunImageArtifactBlock(artifact_id=artifact_id))
            else:
                blocks.append(RunTextBlock(text=str(block.get("text", ""))))
        elif block_type == "image":
            artifact_id = block.get("id")
            if not isinstance(artifact_id, str) or not artifact_id:
                raise ValueError("public image content requires an Artifact id")
            blocks.append(RunImageArtifactBlock(artifact_id=artifact_id))
        elif block_type in {"tool_call", "invalid_tool_call"}:
            # AI tool calls have a dedicated typed field and must not be copied.
            continue
        else:
            raise ValueError(f"unsupported public content block: {block_type!r}")
    return blocks
