from __future__ import annotations

import asyncio
import base64
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from operator import add
from typing import Annotated, Any, Literal, cast

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.messages.content import ImageContentBlock, create_image_block
from langchain_core.tools import BaseTool, ToolException, tool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import NodeError, NodeTimeoutError
from langgraph.graph import END, START, MessagesState, StateGraph, add_messages
from langgraph.graph.message import Messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode, ToolRuntime
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command, Overwrite, RetryPolicy, Send, StreamWriter
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from app.domain.errors import (
    ToolCallError,
    ModelCallTimeout,
)
from app.domain.execution import (
    ContextUpdatedEvent, CycleStartedEvent, ExecutionSettings, MessageValidationFailedEvent, ToolCallEvent,
    TaskAgentCompletion,
    ReasonCode,
    TaskRunResult,
    TaskRunStatus,
)
from app.domain.resources import LLMProfileSettings, CapabilityCatalog, CapabilityColumnSnapshot, ResourceDefinitionSnapshot, top_level_skills
from app.domain.ids import ArtifactId, TaskRunId, TestRunId, is_tool_call_id
from app.domain.planning import TestTask, TestTaskType
from app.llm import ModelContextWindow, ModelImageWindow
from app.artifacts import ArtifactStore
from app import llm
from app.llm import ChatModelClient, should_retry_model_call
from app.resources.prompts import PromptCatalog, PromptDefinition
from app.resources.static_resources import RESOURCE_READ_TOOL_NAMES


_JSON_VALUE = TypeAdapter(JsonValue)
MESSAGE_PUBLISHING_NODES = frozenset({
    "initialize", "cycle_guard", "model", "validate", "announce_tools", "after_tools",
})


class TaskAgentGraphState(MessagesState):
    # ToolNode writes raw returns here until their images and request order are resolved.
    tool_results: Annotated[list[ToolMessage], add]
    cycle_count: int
    model_response_attempt: int
    completion: TaskAgentCompletion | None
    route: Literal["cycle_guard", "model", "tools", "end"]


class FinishTaskRunToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["passed", "failed", "blocked"]
    summary: str = Field(min_length=1)
    memory: str | None = None


@tool(args_schema=FinishTaskRunToolInput)
async def finish_task(status: str, summary: str, memory: str | None = None) -> str:
    """Finish this task with passed, failed or blocked status.

    For every status, summary must describe the observations and reasoning supporting
    the selected conclusion, and how they relate to this task's success criteria.
    Optionally retain observations needed by later tasks in memory, including actual
    values, their source and relevant image artifact IDs. Do not copy the full history.
    """

    receipt = f"{status}: {summary}"
    if memory and memory.strip():
        receipt += f"\n\nSubmitted memory:\n{memory}"
    return receipt


finish_task.metadata = {"tool_source": "builtin:task_agent"}


@dataclass(frozen=True)
class TaskAgentContext:
    """Task-local facts prepared by the executor for one TaskRun.

    This task-local input is not persisted; the plan, run environment, and
    completed TaskRuns remain authoritative. Live dependencies stay separate.
    """

    test_run_id: TestRunId
    task_run_id: TaskRunId
    task: TestTask
    memory_text: str


@dataclass(frozen=True)
class TaskAgentRuntimeContext:
    """Per-task framework context with frozen execution settings and live image access."""

    task_context: TaskAgentContext
    artifacts: ArtifactStore
    execution: ExecutionSettings
    capability_catalog: CapabilityCatalog[CapabilityColumnSnapshot]

    @property
    def max_cycles(self) -> int:
        return self.execution.max_cycles_by_task_type[self.task_context.task.definition.type]


@tool
async def read_image_artifact(
    artifact_id: ArtifactId, runtime: ToolRuntime[TaskAgentRuntimeContext, TaskAgentGraphState],
) -> list[ImageContentBlock]:
    """Read an original saved image by its artifact_id within this run.

    Copy the artifact ID disclosed before an image or retained in task memory.
    This returns a previously saved image, not a fresh observation. A reference
    image remains a reference; rereading it does not make it an observed target.
    """
    try:
        content, mime_type = await runtime.context.artifacts.load_image_for_task(
            artifact_id, task_run_id=runtime.context.task_context.task_run_id,
        )
    except LookupError as exc:
        raise ToolException(str(exc)) from exc
    except FileNotFoundError as exc:
        raise ToolException(
            f"Original file for image artifact {artifact_id} is missing. "
            "Read another available image or obtain a new observation; do not infer the missing image's contents."
        ) from exc
    return [create_image_block(id=artifact_id, base64=base64.b64encode(content).decode("ascii"), mime_type=mime_type)]


read_image_artifact.handle_tool_error = True
read_image_artifact.metadata = {"tool_source": "builtin:task_agent", "repeatable": True}
TASK_AGENT_TOOLS = (read_image_artifact, finish_task)


@dataclass(frozen=True)
class TaskAgentBuildParams:
    """Factory input with task facts, external capabilities and the run's model selection."""

    task_context: TaskAgentContext
    tools: tuple[BaseTool, ...]
    capability_catalog: CapabilityCatalog[CapabilityColumnSnapshot]
    model_profile: LLMProfileSettings
    execution: ExecutionSettings


class TaskAgentFactory:
    def __init__(
        self, *, artifacts: ArtifactStore,
        prompt_catalog: PromptCatalog,
    ) -> None:
        self.artifacts = artifacts
        self.prompt_catalog = prompt_catalog

    async def build(
        self, *, build_params: TaskAgentBuildParams,
        run_cancellation_event: asyncio.Event, checkpointer: BaseCheckpointSaver[Any] | None,
    ) -> tuple[CompiledStateGraph[TaskAgentGraphState, TaskAgentRuntimeContext], TaskAgentGraphState, TaskAgentRuntimeContext]:
        model_client = llm.create_model_client(build_params.model_profile)
        prompt = self.prompt_catalog.prompt_for_task_type(build_params.task_context.task.definition.type)
        runtime_context = TaskAgentRuntimeContext(
            task_context=build_params.task_context, artifacts=self.artifacts, execution=build_params.execution,
            capability_catalog=build_params.capability_catalog,
        )
        runtime = _TaskRuntime(
            runtime_context=runtime_context, run_cancellation_event=run_cancellation_event,
            model_client=model_client, prompt_definition=prompt, tools=build_params.tools,
            available_skills=top_level_skills(build_params.capability_catalog.visible_resources()),
            model_context_window=ModelContextWindow(model_profile=model_client.profile_snapshot, tools=build_params.tools),
            model_image_window=ModelImageWindow(history_rounds=runtime_context.execution.image_history_rounds),
        )
        graph = StateGraph(TaskAgentGraphState, context_schema=TaskAgentRuntimeContext)
        graph.add_node("initialize", runtime.initialize)
        graph.add_node("cycle_guard", runtime.cycle_guard)
        graph.add_node("model", runtime.call_model, retry_policy=RetryPolicy(
            initial_interval=0.25, backoff_factor=2, max_interval=1,
            max_attempts=runtime_context.execution.model_call_max_attempts, jitter=False, retry_on=should_retry_model_call,
        ))
        graph.add_node("validate", runtime.validate_message)
        graph.add_node("announce_tools", runtime.announce_tools)
        nodes_before_tools = set(graph.nodes)
        graph.add_node(
            "tools", ToolNode(build_params.tools, messages_key="tool_results", awrap_tool_call=runtime.execute_unless_cancelled),
            timeout=runtime_context.execution.tool_call_timeout_seconds,
            # LangGraph injects NodeError but omits it from StateNode's type.
            error_handler=runtime.handle_tool_error,  # type: ignore[reportArgumentType]
        )
        framework_tool_nodes = set(graph.nodes) - nodes_before_tools - {"tools"}
        # An error handler takes an extra superstep. Join after both direct returns and handler updates.
        graph.add_node("after_tools", runtime.after_tools, defer=True)
        graph.add_edge(START, "initialize")
        graph.add_edge("initialize", "cycle_guard")
        graph.add_conditional_edges("cycle_guard", lambda state: state["route"], {"model": "model", "end": END})
        graph.add_conditional_edges("model", lambda state: "end" if state["completion"] else "validate",
                                    {"end": END, "validate": "validate"})
        graph.add_conditional_edges("validate", lambda state: state["route"],
                                    {"tools": "announce_tools", "cycle_guard": "cycle_guard", "end": END})
        graph.add_edge("tools", "after_tools")
        graph.add_conditional_edges("after_tools", lambda state: state["route"], {"cycle_guard": "cycle_guard", "end": END})
        publishing_nodes = set(graph.nodes) - framework_tool_nodes - {"tools", START, END}
        if publishing_nodes != MESSAGE_PUBLISHING_NODES:
            raise ValueError(
                "Message publishing nodes do not match graph: "
                f"missing={sorted(publishing_nodes - MESSAGE_PUBLISHING_NODES)}, "
                f"extra={sorted(MESSAGE_PUBLISHING_NODES - publishing_nodes)}"
            )
        initial_state: TaskAgentGraphState = {
            "messages": [], "tool_results": [], "cycle_count": 0, "model_response_attempt": 0, "completion": None, "route": "cycle_guard",
        }
        return graph.compile(checkpointer=checkpointer), initial_state, runtime_context


@dataclass
class _TaskRuntime:
    runtime_context: TaskAgentRuntimeContext
    run_cancellation_event: asyncio.Event
    model_client: ChatModelClient
    prompt_definition: PromptDefinition | None
    tools: tuple[BaseTool, ...]
    available_skills: list[ResourceDefinitionSnapshot]
    model_context_window: ModelContextWindow
    model_image_window: ModelImageWindow
    bound_model: Any = field(default=None, init=False)
    tool_call_errors: dict[str, Exception] = field(default_factory=dict, init=False)

    @property
    def repeatable_tools(self) -> set[str]:
        names = set()
        for tool in self.tools:
            metadata = tool.metadata or {}
            if metadata.get("tool_source", "").startswith("mcp:"):
                repeatable = tool.name in self.runtime_context.execution.repeatable_tools
            else:
                repeatable = metadata.get("repeatable") is True
            if repeatable:
                names.add(tool.name)
        return names

    async def initialize(self, state: TaskAgentGraphState) -> dict[str, object]:
        return {"messages": [
            SystemMessage(content=self.prompt_definition.text if self.prompt_definition is not None else ""),
            HumanMessage(content=json.dumps({
                "task": self.runtime_context.task_context.task.model_dump(mode="json"),
                "max_cycles": self.runtime_context.max_cycles,
                "max_tool_calls_per_round": self.runtime_context.execution.max_tool_calls_per_round,
                "repeatable_tools": sorted(self.repeatable_tools),
                "memory_text": self.runtime_context.task_context.memory_text,
                "available_skills": [entry.model_dump(include={"source_id", "uri", "name", "description"})
                                     for entry in self.available_skills],
            }, ensure_ascii=False)),
        ], "route": "cycle_guard"}

    async def cycle_guard(self, state: TaskAgentGraphState, writer: StreamWriter) -> dict[str, object]:
        # The previous graph update publishes completed sibling receipts before a fatal error ends the run.
        if self.tool_call_errors:
            raise next(iter(self.tool_call_errors.values()))
        if self.run_cancellation_event.is_set():
            return self._completion(TaskRunStatus.CANCELLED, ReasonCode.USER_CANCELLED, "Cancelled by user", state["cycle_count"])
        if state["cycle_count"] >= self.runtime_context.max_cycles:
            return self._completion(TaskRunStatus.BLOCKED, ReasonCode.CYCLE_LIMIT,
                                    "Decision round limit reached", state["cycle_count"])
        cycle_count = state["cycle_count"] + 1
        task = self.runtime_context.task_context
        writer(CycleStartedEvent(test_run_id=task.test_run_id, task_run_id=task.task_run_id, cycle_count=cycle_count))
        return {"cycle_count": cycle_count, "route": "model"}

    async def call_model(self, state: TaskAgentGraphState, writer: StreamWriter) -> dict[str, object]:
        if self.run_cancellation_event.is_set():
            return self._completion(TaskRunStatus.CANCELLED, ReasonCode.USER_CANCELLED, "Cancelled by user", state["cycle_count"])
        if self.bound_model is None:
            self.bound_model = self.model_client.create_model().bind_tools(
                self.tools, parallel_tool_calls=self.runtime_context.execution.max_tool_calls_per_round > 1,
            )
        task = self.runtime_context.task_context
        selected_messages = self.model_context_window.select_messages(state["messages"])
        writer(ContextUpdatedEvent(test_run_id=task.test_run_id, task_run_id=task.task_run_id,
                                   context=self.model_context_window.build_context_snapshot(selected_messages)))
        try:
            response = await asyncio.wait_for(self.bound_model.ainvoke(selected_messages), timeout=self.model_client.timeout_seconds)
        except TimeoutError as exc:
            raise ModelCallTimeout("Model call timed out") from exc
        if not isinstance(response, AIMessage):
            raise TypeError("chat model must return AIMessage")
        return {"messages": [response], "model_response_attempt": state["model_response_attempt"] + 1}

    def _tool_request_error(self, calls: list[ToolCall]) -> str | None:
        limit = self.runtime_context.execution.max_tool_calls_per_round
        if not 1 <= len(calls) <= limit:
            return f"Return between 1 and {limit} tool calls per round."
        counts = Counter(call["name"] for call in calls)
        unavailable = counts.keys() - {tool.name for tool in self.tools}
        if unavailable:
            return f"Tool is not available: {', '.join(sorted(unavailable))}"
        if finish_task.name in counts:
            if len(calls) != 1:
                return "finish_task must be the only call in its round."
            try:
                FinishTaskRunToolInput.model_validate(calls[0]["args"])
            except ValueError as exc:
                return str(exc)
        repeated = {name for name, count in counts.items() if count > 1} - self.repeatable_tools
        if repeated:
            return f"Tool may be called only once per round: {', '.join(sorted(repeated))}"
        return None

    async def validate_message(self, state: TaskAgentGraphState, writer: StreamWriter) -> dict[str, object]:
        message = state["messages"][-1]
        assert isinstance(message, AIMessage)
        call_ids = [call.get("id") for call in message.tool_calls]
        can_pair = (
            not message.invalid_tool_calls and all(is_tool_call_id(call_id) for call_id in call_ids)
            and len(set(call_ids)) == len(call_ids) and all(call["name"] for call in message.tool_calls)
        )
        if can_pair:
            reason = self._tool_request_error(message.tool_calls)
        else:
            reason = "Each tool call needs valid arguments, a name and a non-empty id unique within this round."
        if reason is None:
            return {"route": "tools"}
        assert message.id is not None
        task = self.runtime_context.task_context
        writer(MessageValidationFailedEvent(test_run_id=task.test_run_id, task_run_id=task.task_run_id,
                                            message_id=message.id, attempt=state["model_response_attempt"], reason=reason))
        # The original AI message is already audited. Only pairable calls can stay in provider history.
        repairs: list[BaseMessage] = []
        if can_pair:
            repairs.extend(ToolMessage(content=reason, tool_call_id=call["id"], name=call["name"], status="error")
                           for call in message.tool_calls)
        else:
            repairs.append(RemoveMessage(id=message.id))
        if self.run_cancellation_event.is_set():
            return {"messages": repairs,
                    **self._completion(TaskRunStatus.CANCELLED, ReasonCode.USER_CANCELLED, "Cancelled by user", state["cycle_count"])}
        if state["cycle_count"] >= self.runtime_context.max_cycles:
            return {"messages": repairs, "route": "cycle_guard"}
        if state["model_response_attempt"] >= self.runtime_context.execution.model_response_max_attempts:
            return {"messages": repairs,
                    **self._completion(TaskRunStatus.BLOCKED, ReasonCode.INVALID_MODEL_RESPONSE, reason, state["cycle_count"])}
        repairs.append(HumanMessage(content=f"Correct the tool request for the next round. {reason}"))
        return {"messages": repairs, "route": "cycle_guard"}

    async def announce_tools(self, state: TaskAgentGraphState, writer: StreamWriter) -> Command[Literal["tools", "__end__"]]:
        request = state["messages"][-1]
        assert isinstance(request, AIMessage)
        if self.run_cancellation_event.is_set():
            return Command(update={
                "messages": [_cancelled_tool_reply(call) for call in request.tool_calls],
                **self._completion(TaskRunStatus.CANCELLED, ReasonCode.USER_CANCELLED,
                                   "Cancelled before tool execution", state["cycle_count"]),
            }, goto="__end__")
        writer([self._tool_event("tool.started", call, state["cycle_count"]) for call in request.tool_calls])
        return Command(goto=[Send("tools", [call]) for call in request.tool_calls])

    async def execute_unless_cancelled(
        self, request: ToolCallRequest,
        execute: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        if self.run_cancellation_event.is_set():
            return _cancelled_tool_reply(request.tool_call)
        return await execute(request)

    def _tool_event(
        self, phase: Literal["tool.started", "tool.succeeded"], call: ToolCall, cycle_count: int,
    ) -> ToolCallEvent:
        task = self.runtime_context.task_context
        return ToolCallEvent(
            test_run_id=task.test_run_id,
            task_run_id=task.task_run_id,
            type=phase,
            cycle_count=cycle_count,
            call_id=cast(str, call["id"]),
            tool_name=call["name"],
        )

    def handle_tool_error(
        self, calls: list[ToolCall], error: NodeError,
    ) -> Command[Literal["after_tools"]]:
        """Keep timeouts recoverable and preserve sibling results before propagating a tool failure."""
        call, = calls
        if not isinstance(error.error, Exception):
            raise error.error
        if not isinstance(error.error, NodeTimeoutError):
            self.tool_call_errors[cast(str, call["id"])] = error.error
            return Command(goto="after_tools")
        return Command(update={"tool_results": [ToolMessage(
            content=("Tool execution timed out; the operation may have partially executed. "
                     "Unreceived results are unconfirmed. No operation was automatically replayed. "
                     "Observe the target before deciding the next action."),
            tool_call_id=call["id"], name=call["name"], status="error",
        )]}, goto="after_tools")

    async def _prepare_tool_result(
        self, result: ToolMessage, *, existing_artifact_id: ArtifactId | None = None,
    ) -> ToolMessage:
        """Save new images, disclose image identities and project content."""
        content: list[dict[str, Any]] = []
        image_references: dict[str, str] = {}
        try:
            for block in result.content_blocks:
                saved_block = dict(block)
                if block.get("type") == "image":
                    encoded = block.get("base64")
                    mime_type = block.get("mime_type")
                    if not isinstance(encoded, str) or not isinstance(mime_type, str):
                        raise ValueError("Images must contain inline base64 and MIME type")
                    raw = await asyncio.to_thread(base64.b64decode, encoded, validate=True)
                    artifact_id = existing_artifact_id
                    if artifact_id is None:
                        artifact = await self.runtime_context.artifacts.save_image(
                            task_run_id=self.runtime_context.task_context.task_run_id, content=raw, mime_type=mime_type,
                        )
                        artifact_id = artifact.id
                    saved_block["id"] = artifact_id
                    image_references[encoded] = f"[Image artifact {artifact_id}]"
                    image_references[f"data:{mime_type};base64,{encoded}"] = image_references[encoded]
                    content.append({"type": "text", "text": f"[Image artifact {artifact_id}]"})
                elif block.get("type") != "text":
                    raise ValueError(f"Unsupported tool content block: {block.get('type')!r}")
                content.append(saved_block)
            # Adapter structuredContent is projected once, then removed from checkpoints.
            structured = None
            has_structured_content = isinstance(result.artifact, dict) and "structured_content" in result.artifact
            if has_structured_content:
                structured = _JSON_VALUE.validate_python(result.artifact["structured_content"])
            already_in_text = False
            for block in content:
                if block.get("type") != "text":
                    continue
                try:
                    text_value = json.loads(block["text"])
                except (ValueError, TypeError):
                    continue
                already_in_text |= text_value == structured
                projected = _project_structured_tool_content(text_value, image_references)
                if projected != text_value:
                    block["text"] = json.dumps(projected, ensure_ascii=False)
            if has_structured_content and not already_in_text:
                content.append({"type": "text", "text": json.dumps(
                    _project_structured_tool_content(structured, image_references), ensure_ascii=False,
                )})
        except Exception as exc:
            raise ToolCallError("Tool result processing failed") from exc
        resource_address = result.artifact if result.name in RESOURCE_READ_TOOL_NAMES else None
        return result.model_copy(update={"content": content, "artifact": resource_address})

    async def _prepare_tool_receipts(
        self, tool_calls: list[ToolCall], tool_results: list[ToolMessage], *, cycle_count: int, writer: StreamWriter,
    ) -> list[ToolMessage]:
        results_by_id = {result.tool_call_id: result for result in tool_results}
        receipts: list[ToolMessage] = []
        for call in tool_calls:
            call_id = cast(str, call["id"])
            if call_id in self.tool_call_errors:
                continue
            result = results_by_id[call_id]
            existing_artifact_id = (call["args"]["artifact_id"]
                                    if call["name"] == read_image_artifact.name and result.status == "success" else None)
            try:
                receipts.append(await self._prepare_tool_result(result, existing_artifact_id=existing_artifact_id))
            except ToolCallError as exc:
                self.tool_call_errors[call_id] = exc
                continue
            if result.status == "success":
                writer([self._tool_event("tool.succeeded", call, cycle_count)])
        return receipts

    async def after_tools(self, state: TaskAgentGraphState, writer: StreamWriter) -> dict[str, object]:
        request = state["messages"][-1]
        assert isinstance(request, AIMessage)
        receipts = await self._prepare_tool_receipts(
            request.tool_calls, state["tool_results"], cycle_count=state["cycle_count"], writer=writer,
        )
        update: dict[str, object] = {"route": "cycle_guard", "tool_results": Overwrite([]), "messages": receipts}
        if self.tool_call_errors:
            return update
        messages = cast(list[BaseMessage], add_messages(cast(Messages, state["messages"]), cast(Messages, receipts)))
        # Product image retention policy; add_messages replaces these messages
        # by ID without mutating earlier State snapshots or persisted events.
        replacements = self.model_image_window.collect_expired_updates(messages)
        update["messages"] = [*replacements, *receipts]
        error = next((receipt for receipt in receipts if receipt.status == "error"), None)
        if self.run_cancellation_event.is_set():
            update.update(self._completion(TaskRunStatus.CANCELLED, ReasonCode.USER_CANCELLED, "Cancelled by user", state["cycle_count"]))
        elif error is not None:
            if (state["cycle_count"] < self.runtime_context.max_cycles
                    and state["model_response_attempt"] >= self.runtime_context.execution.model_response_max_attempts):
                update.update(self._completion(TaskRunStatus.BLOCKED, ReasonCode.TOOL_FAILED, error.text, state["cycle_count"]))
        elif request.tool_calls[0]["name"] == finish_task.name:
            terminal = FinishTaskRunToolInput.model_validate(request.tool_calls[0]["args"])
            status = TaskRunStatus(terminal.status)
            reason = {TaskRunStatus.PASSED: ReasonCode.COMPLETED, TaskRunStatus.BLOCKED: ReasonCode.AGENT_BLOCKED,
                      TaskRunStatus.FAILED: ReasonCode.GOAL_UNREACHABLE if self.runtime_context.task_context.task.definition.type == TestTaskType.ACT else ReasonCode.ASSERTION_FAILED}[status]
            update.update(self._completion(status, reason, terminal.summary, state["cycle_count"], memory=terminal.memory))
        else:
            update["model_response_attempt"] = 0
        return update

    @staticmethod
    def _completion(status: TaskRunStatus, reason_code: ReasonCode, summary: str,
                    cycle_count: int, *, memory: str | None = None) -> dict[str, object]:
        return {"completion": TaskAgentCompletion(status=status,
                    result=TaskRunResult(reason_code=reason_code, summary=summary or reason_code.value, memory=memory),
                    cycle_count=cycle_count), "route": "end"}


def _cancelled_tool_reply(call: ToolCall) -> ToolMessage:
    return ToolMessage(content="Cancelled before execution", tool_call_id=call["id"], name=call["name"], status="error")


def _project_structured_tool_content(
    structured: JsonValue, image_references: dict[str, str],
) -> JsonValue:
    """Keep structured facts in model-visible content without nested image copies."""
    if isinstance(structured, str):
        return image_references.get(structured, structured)
    if isinstance(structured, list):
        return [_project_structured_tool_content(value, image_references) for value in structured]
    if isinstance(structured, dict):
        return {key: _project_structured_tool_content(value, image_references) for key, value in structured.items()}
    return structured
