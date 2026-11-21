"""Bounded planning with reference-only execution capabilities and resource tools."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from operator import add
from typing import Annotated, Literal, NotRequired, TypedDict, cast

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolCall, ToolMessage
from langchain_core.tools import BaseTool, tool
from langgraph.config import get_stream_writer
from langgraph.errors import NodeError, NodeTimeoutError
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command, Overwrite, RetryPolicy, Send
from langsmith import tracing_context

from app.domain.errors import ModelCallTimeout, PlanningFailure
from app.domain.planning import TestPlanContent, TestPlanPlanningContext, TestTaskDefinition
from app.domain.resources import top_level_skills
from app.llm import ChatModelClient, ModelContextWindow, should_retry_model_call
from app.llm.tool_calls import pair_tool_receipts, repair_tool_call_messages, repeatable_tool_names, tool_call_request_error
from app.resources.prompts import PromptDefinition


PlanDraft = TestPlanContent[TestTaskDefinition]


class PlanningProgress(TypedDict):
    """Graph progress from custom events and tool updates. The service adds request ownership."""

    type: Literal["planning.cycle_started", "planning.validated", "planning.response_invalid", "planning.tool_started", "planning.tool_completed"]
    cycle_count: int
    max_cycles: NotRequired[int]
    tool_call_id: NotRequired[str]
    tool_name: NotRequired[str]
    status: NotRequired[Literal["success", "error"]]
    reason: NotRequired[str | None]


class PlanningGraphState(MessagesState):
    tool_results: Annotated[list[ToolMessage], add]
    cycle_count: int
    consecutive_errors: int
    result: PlanDraft | None
    error: str | None
    route: Literal["model", "tools", "cycle_guard", "end"]


@tool(args_schema=PlanDraft)
async def finish_plan(title: str, setup_steps: list[str], assumptions: list[str], tasks: list[TestTaskDefinition]) -> str:
    """Submit the complete semantic test plan, including all tasks and observable criteria.

    Describe task direction in natural language, never fixed key scripts or invented
    target observations. This submits a draft for validation and human confirmation.
    """
    return f"Plan accepted: {title}"


finish_plan.metadata = {"tool_source": "builtin:planning"}


class PlanningGraph:
    def __init__(self, prompt_definition: PromptDefinition | None) -> None:
        self.prompt_definition = prompt_definition

    def _build(
        self, model_client: ChatModelClient, planning_context: TestPlanPlanningContext,
        resource_tools: tuple[BaseTool, ...],
    ) -> StateGraph[PlanningGraphState, TestPlanPlanningContext]:
        settings = planning_context.planning_setting
        tools = (*resource_tools, finish_plan)
        bound_model = model_client.create_model().bind_tools(tools, parallel_tool_calls=settings.max_tool_calls_per_round > 1)
        context_window = ModelContextWindow(model_profile=model_client.profile_snapshot, tools=tools)
        repeatable_tools = repeatable_tool_names(tools)

        async def cycle_guard(state: PlanningGraphState) -> dict[str, object]:
            if state["cycle_count"] >= settings.max_cycles:
                return {"route": "end", "error": f"规划决策轮次耗尽（{settings.max_cycles} 轮）"}
            if state["consecutive_errors"] >= settings.model_response_max_attempts:
                return {"route": "end", "error": f"规划连续纠错额度耗尽：{state['error']}"}
            cycle_count = state["cycle_count"] + 1
            get_stream_writer()(PlanningProgress(type="planning.cycle_started", cycle_count=cycle_count, max_cycles=settings.max_cycles))
            return {"cycle_count": cycle_count, "route": "model"}

        async def call_model(state: PlanningGraphState) -> dict[str, object]:
            try:
                response = await asyncio.wait_for(
                    bound_model.ainvoke(context_window.select_messages(state["messages"])),
                    timeout=model_client.timeout_seconds,
                )
            except TimeoutError as exc:
                raise ModelCallTimeout("模型调用超时") from exc
            if not isinstance(response, AIMessage):
                raise TypeError("规划模型必须返回 AIMessage")
            return {"messages": [response]}

        async def validate_response(state: PlanningGraphState) -> dict[str, object]:
            response = state["messages"][-1]
            assert isinstance(response, AIMessage)
            reason = tool_call_request_error(
                response, tools=tools, repeatable_tools=repeatable_tools, terminal_tool_name=finish_plan.name,
                max_calls=settings.max_tool_calls_per_round,
                count_error="Return at least one allowed tool call. Split oversized requests across rounds.",
            )
            if reason is None:
                return {"route": "tools"}
            get_stream_writer()(PlanningProgress(type="planning.response_invalid", cycle_count=state["cycle_count"], reason=reason))
            repairs = repair_tool_call_messages(response, reason)
            repairs.append(HumanMessage(content=f"Correct the tool request for the next round. {reason}"))
            return {"messages": repairs, "consecutive_errors": state["consecutive_errors"] + 1, "error": reason, "route": "cycle_guard"}

        async def announce_tools(state: PlanningGraphState) -> Command[Literal["tools"]]:
            response = state["messages"][-1]
            assert isinstance(response, AIMessage)
            writer = get_stream_writer()
            for call in response.tool_calls:
                writer(PlanningProgress(type="planning.tool_started", cycle_count=state["cycle_count"],
                                        tool_call_id=cast(str, call["id"]), tool_name=call["name"]))
            return Command(goto=[Send("tools", [call]) for call in response.tool_calls])

        def handle_tool_timeout(calls: list[ToolCall], error: NodeError) -> Command[Literal["after_tools"]]:
            if not isinstance(error.error, NodeTimeoutError):
                raise error.error
            call, = calls
            return Command(update={"tool_results": [ToolMessage(
                content="Resource tool timed out; no result was received. No call was automatically replayed.",
                tool_call_id=cast(str, call["id"]), name=call["name"], status="error",
            )]}, goto="after_tools")

        async def after_tools(state: PlanningGraphState) -> dict[str, object]:
            response = state["messages"][-1]
            assert isinstance(response, AIMessage)
            receipts = [receipt for _, receipt in pair_tool_receipts(response.tool_calls, state["tool_results"])]
            update: dict[str, object] = {"messages": receipts, "tool_results": Overwrite([]), "route": "cycle_guard"}
            error = next((receipt for receipt in receipts if receipt.status == "error"), None)
            if error is not None:
                update.update(consecutive_errors=state["consecutive_errors"] + 1, error=error.text)
            elif response.tool_calls[0]["name"] == finish_plan.name:
                draft = PlanDraft.model_validate(response.tool_calls[0]["args"])
                get_stream_writer()(PlanningProgress(type="planning.validated", cycle_count=state["cycle_count"], max_cycles=settings.max_cycles))
                update.update(result=draft, error=None, route="end")
            else:
                update.update(consecutive_errors=0, error=None)
            return update

        graph = StateGraph(PlanningGraphState, context_schema=TestPlanPlanningContext)
        graph.add_node("cycle_guard", cycle_guard)
        graph.add_node("model", call_model, retry_policy=RetryPolicy(
            initial_interval=0.25, backoff_factor=2, max_interval=1,
            max_attempts=settings.model_call_max_attempts, jitter=False, retry_on=should_retry_model_call,
        ))
        graph.add_node("validate", validate_response)
        graph.add_node("announce_tools", announce_tools)
        graph.add_node("tools", ToolNode(tools, messages_key="tool_results"), timeout=settings.tool_call_timeout_seconds,
                       error_handler=handle_tool_timeout)  # type: ignore[reportArgumentType]
        # A timed-out branch publishes its receipt one superstep after normal returns.
        graph.add_node("after_tools", after_tools, defer=True)
        graph.add_edge(START, "cycle_guard")
        graph.add_conditional_edges("cycle_guard", lambda state: state["route"], {"model": "model", "end": END})
        graph.add_edge("model", "validate")
        graph.add_conditional_edges("validate", lambda state: state["route"], {"tools": "announce_tools", "cycle_guard": "cycle_guard"})
        graph.add_edge("tools", "after_tools")
        graph.add_conditional_edges("after_tools", lambda state: state["route"], {"cycle_guard": "cycle_guard", "end": END})
        return graph

    async def generate(
        self, planning_context: TestPlanPlanningContext, *, model_client: ChatModelClient,
        resource_tools: tuple[BaseTool, ...], previous_plan: PlanDraft | None = None,
        on_progress: Callable[[PlanningProgress], Awaitable[None]] | None = None,
    ) -> PlanDraft:
        catalog = planning_context.capability_catalog
        initial_messages: list[AnyMessage] = [
            SystemMessage(content=self.prompt_definition.text if self.prompt_definition is not None else ""),
            HumanMessage(content=json.dumps({
                "test_case_content": planning_context.test_case_content.model_dump(mode="json"),
                "previous_plan": previous_plan.model_dump(mode="json") if previous_plan else None,
                "user_input": planning_context.user_input,
                "execution_tools": [definition.model_dump(mode="json") for definition in catalog.tool_catalog.tools
                                    if definition.source_id.startswith("mcp:") and catalog.column_is_selected(definition.source_id)],
                "available_skills": [skill.model_dump(include={"source_id", "uri", "name", "description"})
                                     for skill in top_level_skills(catalog.visible_resources())],
            }, ensure_ascii=False)),
        ]
        result: PlanDraft | None = None
        error: str | None = None
        initial_state = PlanningGraphState(
            messages=initial_messages, tool_results=[], cycle_count=0, consecutive_errors=0,
            result=None, error=None, route="cycle_guard",
        )
        cycle_count = initial_state["cycle_count"]
        try:
            with tracing_context(enabled=False):
                async for part in self._build(model_client, planning_context, resource_tools).compile().astream(
                    initial_state,
                    context=planning_context,
                    config={"recursion_limit": planning_context.planning_setting.max_cycles * 8 + 20},
                    stream_mode=["updates", "custom"], version="v2",
                ):
                    if part["type"] == "custom" and on_progress is not None:
                        await on_progress(cast(PlanningProgress, part["data"]))
                    elif part["type"] == "updates":
                        for update in part["data"].values():
                            if not isinstance(update, dict):
                                continue
                            if "cycle_count" in update:
                                cycle_count = update["cycle_count"]
                            tool_results = update.get("tool_results")
                            if on_progress is not None and isinstance(tool_results, list):
                                for receipt in cast(list[ToolMessage], tool_results):
                                    assert receipt.name is not None
                                    await on_progress(PlanningProgress(
                                        type="planning.tool_completed", cycle_count=cycle_count, tool_call_id=receipt.tool_call_id,
                                        tool_name=receipt.name, status=receipt.status, reason=receipt.text if receipt.status == "error" else None,
                                    ))
                            if update.get("result") is not None:
                                result = update["result"]
                            if "error" in update:
                                error = update["error"]
        except Exception as exc:
            raise PlanningFailure(f"规划调用失败：{exc}") from exc
        if result is None:
            raise PlanningFailure(error or "规划未提交完整计划")
        return PlanDraft.model_validate(result)
