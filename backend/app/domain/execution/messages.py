"""LangChain Message 面向 REST、SSE 与报告的稳定公开投影结构。"""

from __future__ import annotations

from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.domain.ids import ArtifactId, MessageId, ToolCallId


class RunTextBlock(BaseModel):
    """公开消息中的纯文本内容块。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["text"] = "text"
    text: str


class RunImageArtifactBlock(BaseModel):
    """公开消息中的运行图片引用；不会复制图片 base64。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["image_artifact"] = "image_artifact"
    artifact_id: ArtifactId


RunContentBlock = Annotated[
    RunTextBlock | RunImageArtifactBlock,
    Field(discriminator="type"),
]


class RunReasoningBlock(BaseModel):
    """AI 消息中的可读思考正文或明确标记的摘要。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["reasoning_text", "reasoning_summary"]
    text: str


RunAIContentBlock = Annotated[RunTextBlock | RunImageArtifactBlock | RunReasoningBlock, Field(discriminator="type")]
ContentBlockT = TypeVar("ContentBlockT")


class RunToolCall(BaseModel):
    """模型发出的已解析调用，审计保留模型提供的原始名称和标识。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str | None
    name: str
    arguments: dict[str, Any]


class RunInvalidToolCall(BaseModel):
    """保留框架无法解析的模型调用，包括其原始标识和参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str | None
    name: str | None
    arguments: str | None
    error: str | None


class RunMessageBase(BaseModel, Generic[ContentBlockT]):
    """所有公开 Run Message 共享的身份与内容。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    message_id: MessageId
    content: list[ContentBlockT]


class RunSystemMessage(RunMessageBase[RunContentBlock]):
    """TaskAgent 实际使用的系统指令公开投影。"""

    role: Literal["system"] = "system"


class RunHumanMessage(RunMessageBase[RunContentBlock]):
    """用户/运行时上下文和截图观察的公开投影。"""

    role: Literal["human"] = "human"


class RunAIMessage(RunMessageBase[RunAIContentBlock]):
    """模型回复及其工具调用事实的公开投影。"""

    role: Literal["ai"] = "ai"
    tool_calls: list[RunToolCall]
    invalid_tool_calls: list[RunInvalidToolCall]


class RunToolMessage(RunMessageBase[RunContentBlock]):
    """框架工具执行结果的公开投影。"""

    role: Literal["tool"] = "tool"
    tool_call_id: ToolCallId
    name: str | None
    status: Literal["success", "error"]


RunMessage = Annotated[
    RunSystemMessage | RunHumanMessage | RunAIMessage | RunToolMessage,
    Field(discriminator="role"),
]
