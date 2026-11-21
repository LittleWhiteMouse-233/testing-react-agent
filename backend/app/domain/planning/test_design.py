"""测试设计信息家族，拥有从 TestCase 到不可变 TestPlan 的领域合同。

本模块只描述规划过程产生和冻结的业务事实；模型调用与持久化编排分别由
``app.planning`` 应用过程和 persistence 边界负责。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Generic, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.ids import TestCaseId, TestPlanId, TestTaskId
from app.domain.resources import LLMProfileSettings, CapabilityCatalog, CapabilityColumnSnapshot


class TestTaskType(StrEnum):
    """计划任务的业务类型；执行过程据此选择提示词与轮次上限。"""

    ACT = "act"
    JUDGE = "judge"
    GOAL = "goal"


class TestPlanOrigin(StrEnum):
    """计划版本的产生方式，用于区分模型规划与人工修订历史。"""

    PLANNING = "planning"
    REPLANNING = "replanning"
    MANUAL_REVISION = "manual_revision"


class PlanningSettings(BaseModel):
    """配置与不可变规划背景共用的决策限额及交互参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    model_call_max_attempts: int = Field(ge=1, le=10, title="规划模型传输尝试次数", description="单轮模型传输的最多尝试次数，包含首次。")
    model_response_max_attempts: int = Field(ge=1, le=10, title="规划连续纠错次数", description="连续无效模型响应和可纠正工具错误共用的次数。")
    max_tool_calls_per_round: int = Field(strict=True, ge=1, title="规划每轮工具调用上限", description="每个规划决策轮允许的调用总数，1 表示串行，每次重复读取也计一次。")
    tool_call_timeout_seconds: float = Field(gt=0, title="规划工具交互超时", description="每次规划工具完整交互的超时秒数。")
    max_cycles: int = Field(ge=1, le=100, title="规划决策轮次上限", description="每次规划允许的模型决策轮数，包含资源读取及最终提交。")


class TestCaseContent(BaseModel):
    """用户提交的测试意图；由 TestCase 和规划上下文共同复用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=200)
    source_text: str = Field(min_length=1)

    @model_validator(mode="after")
    def text_is_not_blank(self) -> "TestCaseContent":
        if not self.name.strip() or not self.source_text.strip():
            raise ValueError("test case name and source_text must not be blank")
        return self


class TestCase(BaseModel):
    """测试意图的持久化实体；后续 TestPlan 版本通过 ID 归属于它。"""

    model_config = ConfigDict(extra="forbid", frozen=True, from_attributes=True)

    id: TestCaseId
    content: TestCaseContent
    is_archived: bool
    created_at: datetime


class TestTaskDefinition(BaseModel):
    """没有身份的语义任务定义；模型或人工编辑先产生该结构。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_no: int = Field(ge=1)
    type: TestTaskType
    title: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1)
    success_criteria: list[str] = Field(min_length=1)
    jump_back_to_task_no: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def text_is_not_blank(self) -> "TestTaskDefinition":
        if not self.title.strip() or not self.goal.strip():
            raise ValueError("task title and goal must not be blank")
        if any(not criterion.strip() for criterion in self.success_criteria):
            raise ValueError("success_criteria must not contain blank values")
        if self.type == TestTaskType.GOAL:
            if self.jump_back_to_task_no is None or self.jump_back_to_task_no >= self.task_no:
                raise ValueError("Goal jump_back_to_task_no must reference an earlier task_no")
        elif self.jump_back_to_task_no is not None:
            raise ValueError("Only Goal may set jump_back_to_task_no")
        return self


class TestTask(BaseModel):
    """已获得不可变身份的计划任务；只存在于持久化 TestPlan 版本内。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_task_id: TestTaskId
    definition: TestTaskDefinition


TTask = TypeVar("TTask", TestTaskDefinition, TestTask)


class TestPlanContent(BaseModel, Generic[TTask]):
    """有序测试设计内容；泛型参数区分草稿任务与已定身份任务。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=200)
    setup_steps: list[str]
    assumptions: list[str]
    tasks: list[TTask] = Field(min_length=1)

    @model_validator(mode="after")
    def content_is_valid(self) -> "TestPlanContent[TTask]":
        if not self.title.strip():
            raise ValueError("plan title must not be blank")
        if any(not value.strip() for value in self.setup_steps + self.assumptions):
            raise ValueError(
                "setup_steps and assumptions must not contain blank values"
            )
        identified_tasks = [task for task in self.tasks if isinstance(task, TestTask)]
        task_numbers = [task.definition.task_no if isinstance(task, TestTask) else task.task_no
                        for task in self.tasks]
        if task_numbers != list(range(1, len(self.tasks) + 1)):
            raise ValueError("task_no must be consecutive from 1 and match array order")
        task_ids = [task.test_task_id for task in identified_tasks]
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("test_task_id values must be unique")
        return self


class TestPlanPlanningContext(BaseModel):
    """规划准备时固定的输入与模型审计事实，不参与后续版本覆盖。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    test_case_content: TestCaseContent
    planning_model: LLMProfileSettings
    planning_prompt_fingerprint: str | None = Field(min_length=1)
    planning_setting: PlanningSettings
    capability_catalog: CapabilityCatalog[CapabilityColumnSnapshot]
    user_input: str | None = None


class TestPlan(BaseModel):
    """一次不可变、可追溯的测试计划版本；执行仅允许使用最新版本。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: TestPlanId
    test_case_id: TestCaseId
    version_number: int = Field(ge=1)
    origin: TestPlanOrigin
    derived_from_plan_id: TestPlanId | None
    planning_context: TestPlanPlanningContext
    content: TestPlanContent[TestTask]
    created_at: datetime

    @model_validator(mode="after")
    def lineage_is_consistent(self) -> "TestPlan":
        if self.origin != TestPlanOrigin.PLANNING:
            if self.derived_from_plan_id is None:
                raise ValueError("replanning and manual revision require derived_from_plan_id")
        elif self.derived_from_plan_id is not None:
            raise ValueError("initial planning must not have derived_from_plan_id")
        return self


def draft_plan_content(
    content: TestPlanContent[TestTask],
) -> TestPlanContent[TestTaskDefinition]:
    """将已保存的计划投影为规划内容；剥离旧任务身份，保留全部设计事实。"""
    return TestPlanContent[TestTaskDefinition](
        title=content.title,
        setup_steps=content.setup_steps,
        assumptions=content.assumptions,
        tasks=[task.definition for task in content.tasks],
    )


def identify_plan_content(
    content: TestPlanContent[TestTaskDefinition],
) -> TestPlanContent[TestTask]:
    """为一个新计划版本的全部任务一次性分配全新身份。"""

    return TestPlanContent[TestTask](
        title=content.title,
        setup_steps=content.setup_steps,
        assumptions=content.assumptions,
        tasks=[
            TestTask(test_task_id=str(uuid4()), definition=definition)
            for definition in content.tasks
        ],
    )
