"""配置、客户端和工作快照共用的 LLM profile；默认序列化排除令牌。"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, field_validator, model_validator

from app.domain.ids import ModelProfileId


ModelProtocol = Literal["responses", "messages"]

# Request structure, tool dispatch, capacity and authentication belong to the host.
_MANAGED_REQUEST_FIELDS = frozenset({
    "model", "messages", "input", "instructions", "system", "prompt", "tools", "tool_choice",
    "parallel_tool_calls", "max_tool_calls", "mcp_servers", "container", "max_tokens", "max_completion_tokens", "max_output_tokens",
    "previous_response_id", "conversation", "stream", "stream_options", "background", "truncation",
    "api_key", "authorization", "x-api-key", "headers", "extra_headers", "extra_body", "extra_query",
    "base_url", "timeout", "max_retries", "use_responses_api", "use_previous_response_id", "output_version",
})


class LLMProfileSettings(BaseModel):
    """不可变模型部署参数；工作准备时固定副本，公开输出排除令牌。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, json_schema_extra={
        "if": {"properties": {"mode": {"const": "real"}}, "required": ["mode"]},
        "then": {"properties": {"protocol": {"type": "string"}}, "required": ["protocol"]},
    })

    id: ModelProfileId = Field(title="模型配置 ID", description="唯一、稳定的模型配置标识；修改 ID 视为新增模型。")
    mode: Literal["scripted", "real"] = Field(title="模型模式", description="real 为真实服务，scripted 仅用于可控测试。")
    protocol: ModelProtocol | None = Field(default=None, validate_default=True, title="模型协议", description="真实模型必选。responses 使用 OpenAI Responses，messages 使用 Anthropic Messages。")
    base_url: str | None = Field(default=None, title="服务地址", description="填写所选协议的 SDK 基地址，例如 Responses 的 https://api.openai.com/v1 或 Messages 的 https://api.anthropic.com。")
    api_key: str | None = Field(default=None, exclude=True, repr=False, title="模型令牌", description="留空保留已有令牌；新真实模型必须填写。", json_schema_extra={"writeOnly": True, "format": "password"})
    model: str = Field(min_length=1, title="模型名称", description="服务端实际使用的模型名称。")
    request_parameters: dict[str, JsonValue] = Field(default_factory=dict, title="请求参数 JSON",
        description="可选的公开请求体参数，例如 temperature、reasoning 或 thinking。留空沿用服务默认值。认证使用模型令牌。",
        json_schema_extra={"x-json-editor": True, "propertyNames": {"not": {"enum": [*sorted(_MANAGED_REQUEST_FIELDS)]}}})
    timeout_seconds: float = Field(gt=0, title="模型请求超时", description="每次模型调用的超时秒数。")
    context_window_tokens: int = Field(ge=2_048, title="上下文容量", description="模型完整上下文的 token 容量。")
    max_output_tokens: int = Field(ge=1, title="最大输出容量", description="为模型输出预留的 token 数。")
    characters_per_token: float = Field(gt=0, title="每 token 字符数", description="文字容量估算使用的每 token 字符数。")
    tokens_per_image: int = Field(ge=1, title="每张图片容量", description="每张图片估算占用的 token 数。")
    context_safety_margin_tokens: int = Field(ge=0, title="上下文安全余量", description="额外预留的 token 数。")

    @field_validator("protocol")
    @classmethod
    def real_model_has_protocol(cls, protocol: ModelProtocol | None, info: ValidationInfo) -> ModelProtocol | None:
        if info.data.get("mode") == "real" and protocol is None:
            raise ValueError("真实模型必须选择模型协议")
        return protocol

    @field_validator("request_parameters", mode="before")
    @classmethod
    def read_parameters_from_toml(cls, parameters: object, info: ValidationInfo) -> object:
        if info.context == "toml":
            if not isinstance(parameters, str):
                raise ValueError("TOML 中的 request_parameters 必须是 JSON 对象字符串")
            try:
                return json.loads(parameters) if parameters.strip() else {}
            except ValueError:
                raise ValueError("请求参数必须是有效的 JSON 对象") from None
        return parameters

    @field_validator("request_parameters")
    @classmethod
    def validate_request_fields(cls, parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
        for name in parameters:
            if name.lower() in _MANAGED_REQUEST_FIELDS:
                raise ValueError(f"请求字段 {name.lower()} 由应用管理")
        try:
            json.dumps(parameters, allow_nan=False)
        except ValueError:
            raise ValueError("请求参数中的数值必须是有限数") from None
        return parameters

    @model_validator(mode="after")
    def model_parameters_are_valid(self) -> LLMProfileSettings:
        if self.mode == "real" and not self.base_url:
            raise ValueError("base_url is required for real model profiles")
        if self.max_output_tokens + self.context_safety_margin_tokens >= self.context_window_tokens:
            raise ValueError("max_output_tokens plus context_safety_margin_tokens must be smaller than context_window_tokens")
        return self
