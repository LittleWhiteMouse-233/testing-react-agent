from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from typing import Any, cast

from langchain_core.messages import BaseMessage, RemoveMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import add_messages
from langsmith import tracing_context
from mcp import MCPError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.domain.errors import (
    describe_exception,
    ToolCallError,
    ModelContextBudgetExceeded,
    ModelCallTimeout,
)
from app.domain.execution import (
    ContextUpdatedEvent,
    CycleStartedEvent,
    ExecutionErrorEvent,
    MessageAppendedEvent,
    MessageValidationFailedEvent,
    ReasonCode,
    RunEvent,
    TaskAgentCompletion,
    TaskRunResult,
    TaskRunStatus,
    TestRunVerdict,
    TestRunEnvironmentSnapshot,
    ToolCallEvent,
    aggregate_test_run_verdict,
)
from app.domain.ids import TaskRunId
from app.domain.planning import TestTask, TestTaskType
from app.domain.resources import ModelProtocol
from app.execution.task_agent import MESSAGE_PUBLISHING_NODES, TaskAgentContext, TaskAgentFactory, TaskAgentBuildParams
from app.execution.task_agent_events import TaskNodeTiming
from app.persistence.run_repository import SqlAlchemyRunRepository
from app.event_stream.projector import project_run_message


class TaskRunMemory(BaseModel):
    """Model-visible projection of a persisted result and its actual execution origin."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_no: int = Field(ge=1)
    execution_no: int = Field(ge=1)
    memory: str


_TASK_MEMORIES = TypeAdapter(list[TaskRunMemory])


def serialize_task_memories(memories: Sequence[TaskRunMemory]) -> str:
    """Serialize chronological memory projections without exposing database identities."""
    return _TASK_MEMORIES.dump_json(list(memories)).decode("utf-8")


class RunExecutor:
    def __init__(
        self,
        *,
        repository: SqlAlchemyRunRepository,
        agent_factory: TaskAgentFactory,
        checkpoint_path: str,
    ) -> None:
        self.repository = repository
        self.agent_factory = agent_factory
        self.checkpoint_path = checkpoint_path

    async def run(
        self,
        test_run_id: str,
        run_cancellation_event: asyncio.Event,
        tools: tuple[BaseTool, ...],
        environment: TestRunEnvironmentSnapshot,
    ) -> None:
        active_task_run_id: TaskRunId | None = None
        remaining_after_active_task: list[TestTask] = []
        cancellation_completed = False
        try:
            detail = await self.repository.get_test_run_detail(test_run_id)
            await self.repository.start_run(test_run_id)
            task_memories: list[TaskRunMemory] = []
            execution_counts: Counter[str] = Counter()
            goal_failure_counts: Counter[str] = Counter()
            test_tasks = detail.test_plan.content.tasks
            task_index = 0
            async with AsyncSqliteSaver.from_conn_string(
                self.checkpoint_path
            ) as checkpointer:
                with tracing_context(enabled=False):
                    while task_index < len(test_tasks):
                        if run_cancellation_event.is_set():
                            cancellation_completed = True
                            break
                        test_task = test_tasks[task_index]
                        active_task_run_id = (await self.repository.start_task(
                            test_run_id, test_task
                        )).id
                        execution_counts[test_task.test_task_id] += 1
                        remaining_after_active_task = test_tasks[task_index + 1 :]
                        build_params = TaskAgentBuildParams(
                            task_context=TaskAgentContext(
                                test_run_id=test_run_id,
                                task_run_id=active_task_run_id,
                                task=test_task,
                                memory_text=serialize_task_memories(task_memories),
                            ),
                            tools=tools,
                            capability_catalog=environment.capability_catalog,
                            model_profile=environment.execution_model,
                            execution=environment.execution,
                        )
                        completion = await self._execute_task(
                            build_params=build_params,
                            run_cancellation_event=run_cancellation_event,
                            checkpointer=checkpointer,
                        )
                        is_goal_failure = (test_task.definition.type == TestTaskType.GOAL
                                       and completion.status == TaskRunStatus.FAILED)
                        if is_goal_failure:
                            goal_failure_counts[test_task.test_task_id] += 1
                        if is_goal_failure and goal_failure_counts[test_task.test_task_id] >= environment.execution.goal_max_failures:
                            completion = completion.model_copy(update={"result": completion.result.model_copy(
                                update={"reason_code": ReasonCode.GOAL_FAILURE_LIMIT},
                            )})
                        await self.repository.finish_task(
                            active_task_run_id,
                            status=completion.status,
                            result=completion.result,
                            cycle_count=completion.cycle_count,
                        )
                        if completion.result.memory is not None:
                            task_memories.append(TaskRunMemory(
                                task_no=test_task.definition.task_no,
                                execution_no=execution_counts[test_task.test_task_id],
                                memory=completion.result.memory,
                            ))
                        if completion.result.reason_code == ReasonCode.USER_CANCELLED or run_cancellation_event.is_set():
                            cancellation_completed = True
                            break
                        if (completion.status == TaskRunStatus.BLOCKED
                            or completion.result.reason_code == ReasonCode.GOAL_FAILURE_LIMIT
                            or (completion.status == TaskRunStatus.FAILED and test_task.definition.type == TestTaskType.ACT)):
                            if remaining_after_active_task:
                                await self.repository.skip_remaining(
                                    test_run_id,
                                    remaining_after_active_task,
                                )
                            break
                        if is_goal_failure:
                            jump_target = test_task.definition.jump_back_to_task_no
                            assert jump_target is not None
                            task_index = jump_target - 1
                        else:
                            task_index += 1
                        active_task_run_id = None
            task_runs = await self.repository.list_task_runs(test_run_id)
            verdict = (TestRunVerdict.CANCELLED if cancellation_completed
                       else aggregate_test_run_verdict(task_runs, test_tasks))
        except Exception as exc:
            reason = self._reason_for_exception(exc)
            summary = describe_exception(exc, phase="Task agent failed")
            if active_task_run_id is not None:
                current = await self.repository.get_task_run(active_task_run_id)
                if current.status == TaskRunStatus.RUNNING:
                    await self.repository.finish_task(
                        current.id,
                        status=TaskRunStatus.BLOCKED,
                        result=TaskRunResult(
                            reason_code=reason,
                            summary=summary,
                        ),
                        cycle_count=current.cycle_count,
                    )
                    if remaining_after_active_task:
                        await self.repository.skip_remaining(
                            test_run_id,
                            remaining_after_active_task,
                        )
            await self._report_execution_error(test_run_id, reason, summary)
            verdict = TestRunVerdict.BLOCKED

        # Commit once outside execution error handling. A persistence failure
        # must propagate, not trigger another report or terminal write.
        await self.repository.finish_run(
            test_run_id,
            verdict,
        )

    async def _execute_task(
        self,
        *,
        build_params: TaskAgentBuildParams,
        run_cancellation_event: asyncio.Event,
        checkpointer: BaseCheckpointSaver[Any],
    ) -> TaskAgentCompletion:
        task_context = build_params.task_context
        test_run_id = task_context.test_run_id
        task_run_id = task_context.task_run_id
        graph, initial_state, runtime_context = await self.agent_factory.build(
            build_params=build_params,
            run_cancellation_event=run_cancellation_event,
            checkpointer=checkpointer,
        )
        completion: TaskAgentCompletion | None = None
        task_event_prefix = f"{test_run_id}:{task_run_id}"
        stream = graph.astream(
            initial_state,
            context=runtime_context,
            config={"callbacks": [TaskNodeTiming(self.repository, test_run_id, task_run_id)],
                    "configurable": {"thread_id": f"task-run:{task_run_id}"},
                    "recursion_limit": runtime_context.max_cycles * 8 + 20},
            stream_mode=["updates", "custom"],
            version="v2",
            durability="exit",
        )
        # Await graph cleanup before run() handles a stream consumer failure.
        # LangGraph implements astream as an async generator but annotates it as AsyncIterator.
        async with aclosing(stream):  # type: ignore[reportArgumentType]
            async for part in stream:
                if part["type"] == "custom":
                    await self._publish_custom_event(part["data"], task_event_prefix)
                    continue
                node_updates = part["data"]
                if not isinstance(node_updates, dict):
                    raise TypeError("LangGraph updates stream must contain a node mapping")
                await self._publish_message_updates(test_run_id, task_run_id, node_updates, build_params.model_profile.protocol)
                for update in node_updates.values():
                    if not isinstance(update, dict):
                        continue
                    value = update.get("completion")
                    if value is not None:
                        completion = TaskAgentCompletion.model_validate(value)
        if completion is None:
            raise RuntimeError("TaskAgent ended without TaskAgentCompletion")
        return completion

    async def _publish_custom_event(self, event: object, task_event_prefix: str) -> None:
        if isinstance(event, CycleStartedEvent):
            await self.repository.start_cycle(event, dedup_key=f"{task_event_prefix}:{event.cycle_count}:cycle.started")
        elif isinstance(event, list) and all(isinstance(tool_event, ToolCallEvent) for tool_event in event):
            await self.repository.append_events([
                (tool_event, f"{task_event_prefix}:{tool_event.cycle_count}:{tool_event.type}:{tool_event.call_id}")
                for tool_event in event
            ])
        elif isinstance(event, MessageValidationFailedEvent):
            key = f"{task_event_prefix}:validation:{event.message_id}:{event.attempt}"
            await self.repository.append_event(event, dedup_key=key)
        elif isinstance(event, ContextUpdatedEvent):
            await self.repository.append_event(event)
        else:
            raise TypeError(f"Unexpected TaskAgent custom event: {type(event).__name__}")

    async def _publish_message_updates(
        self,
        test_run_id: str,
        task_run_id: str,
        node_updates: Mapping[str, object],
        protocol: ModelProtocol | None,
    ) -> None:
        for node_name, update in node_updates.items():
            # Only application-owned publication boundaries expose messages.
            # after_tools publishes the prepared receipts after saving their images.
            if not isinstance(update, dict) or node_name not in MESSAGE_PUBLISHING_NODES:
                continue
            messages = update.get("messages", [])
            if isinstance(messages, BaseMessage):
                messages = [messages]
            # RemoveMessage repairs the provider conversation; the original response stays in the audit.
            public_messages = [message for message in messages if not isinstance(message, RemoveMessage)]
            normalized_messages = add_messages([], cast(Any, public_messages))
            message_events: list[tuple[RunEvent, str | None]] = []
            for message in normalized_messages:
                if not isinstance(message, BaseMessage):
                    raise TypeError("updates.messages must contain BaseMessage")
                projected = project_run_message(message, protocol=protocol)
                message_events.append(
                    (
                        MessageAppendedEvent(
                            test_run_id=test_run_id,
                            task_run_id=task_run_id,
                            message=projected,
                        ),
                        f"{test_run_id}:{task_run_id}:message:{projected.message_id}",
                    )
                )
            if message_events:
                await self.repository.append_events(message_events)

    async def _report_execution_error(
        self, test_run_id: str, reason: ReasonCode, message: str
    ) -> None:
        await self.repository.append_event(
            ExecutionErrorEvent(
                test_run_id=test_run_id,
                task_run_id=None,
                reason_code=reason,
                message=message or reason.value,
            ),
            dedup_key=f"{test_run_id}:run.error:{reason.value}",
        )

    @staticmethod
    def _reason_for_exception(exc: Exception) -> ReasonCode:
        if isinstance(exc, ModelCallTimeout):
            return ReasonCode.MODEL_UNAVAILABLE
        if isinstance(exc, ModelContextBudgetExceeded):
            return ReasonCode.MODEL_CONTEXT_EXCEEDED
        if isinstance(exc, (ToolCallError, MCPError, TimeoutError)):
            return ReasonCode.TOOL_FAILED
        return ReasonCode.UNEXPECTED_ERROR
