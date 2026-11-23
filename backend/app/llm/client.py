"""固定 LLM profile 的客户端合同、构造入口与真实实现。"""

from __future__ import annotations

from typing import Any, Protocol

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI
from langgraph.types import default_retry_on  # type: ignore[reportPrivateImportUsage]

from app.domain.errors import ModelContextBudgetExceeded
from app.domain.resources import LLMProfileSettings
from app.llm.test_fake import ScriptedChatModelClient


def should_retry_model_call(exception: Exception) -> bool:
    """Use the framework transport policy and application timeout/capacity boundaries."""
    if isinstance(exception, ModelContextBudgetExceeded):
        return False
    return isinstance(exception, TimeoutError) or default_retry_on(exception)


class ChatModelClient(Protocol):
    """绑定一个固定 profile 的模型访问对象；配置路由在工作准备时选择。"""

    profile_snapshot: LLMProfileSettings

    @property
    def model_id(self) -> str: ...

    @property
    def timeout_seconds(self) -> float: ...

    def create_model(self) -> BaseChatModel: ...


def create_model_client(profile: LLMProfileSettings) -> ChatModelClient:
    """只使用准备阶段固定的 profile 构造客户端，不重新查询配置。"""

    return RealChatModelClient(profile) if profile.mode == "real" else ScriptedChatModelClient(profile)


class RealChatModelClient:
    """使用固定 profile 对应的原生消息协议。"""

    def __init__(self, profile: LLMProfileSettings) -> None:
        self.profile_snapshot = profile

    @property
    def model_id(self) -> str:
        return self.profile_snapshot.id

    @property
    def timeout_seconds(self) -> float:
        return self.profile_snapshot.timeout_seconds

    def create_model(self) -> BaseChatModel:
        profile = self.profile_snapshot
        options: dict[str, Any] = {
            "base_url": profile.base_url,
            "api_key": profile.api_key,
            "model": profile.model,
            "timeout": profile.timeout_seconds,
            "max_retries": 0,
        }
        parameters = dict(profile.request_parameters)
        if profile.protocol == "messages":
            for name in ("temperature", "thinking", "output_config"):
                if name in parameters:
                    options[name] = parameters.pop(name)
            return ChatAnthropic(**options, max_tokens_to_sample=profile.max_output_tokens, output_version="v0",
                                 model_kwargs={"extra_body": parameters} if parameters else {})
        if profile.protocol == "responses":
            for name in ("temperature", "reasoning", "include", "store"):
                if name in parameters:
                    options[name] = parameters.pop(name)
            return ChatOpenAI(**options, max_completion_tokens=profile.max_output_tokens, use_responses_api=True,
                              use_previous_response_id=False, output_version="responses/v1", extra_body=parameters or None)
        raise ValueError("真实模型必须选择模型协议")
