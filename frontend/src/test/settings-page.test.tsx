import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { transferableAbortController } from "node:util";
import { message } from "antd";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { $api } from "../api/client";
import SettingsPage from "../pages/SettingsPage";

vi.mock("../api/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("../api/client")>();
  const { default: createFetchClient } = await import("openapi-fetch");
  const { default: createQueryClient } = await import("openapi-react-query");
  const apiFetch = createFetchClient<import("../api/schema").paths>({ baseUrl: "http://localhost", fetch: (request) => fetch(request) });
  return { ...original, apiFetch, $api: createQueryClient(apiFetch) };
});

const schema = {
  type: "object", additionalProperties: false,
  required: ["data_dir", "llm", "execution", "planning", "capability_discovery_timeout_seconds"],
  properties: {
    data_dir: { type: "string", title: "数据目录", description: "运行数据的保存目录" },
    cors_origins: { type: "array", title: "允许的浏览器来源", items: { type: "string" } },
    capability_discovery_timeout_seconds: { type: "number", exclusiveMinimum: 0, title: "能力目录发现超时（秒）", "x-requires-restart": false },
    planning: { type: "object", title: "规划参数", "x-requires-restart": false,
      required: ["max_cycles", "max_tool_calls_per_round", "model_response_max_attempts", "model_call_max_attempts", "tool_call_timeout_seconds"], properties: {
        max_cycles: { type: "integer", minimum: 1, maximum: 100, title: "规划决策轮次上限" },
        max_tool_calls_per_round: { type: "integer", minimum: 1, title: "规划每轮工具调用上限" },
        model_response_max_attempts: { type: "integer", minimum: 1, maximum: 10, title: "规划连续纠错次数" },
        model_call_max_attempts: { type: "integer", minimum: 1, maximum: 10, title: "规划模型传输尝试次数" },
        tool_call_timeout_seconds: { type: "number", exclusiveMinimum: 0, title: "规划工具交互超时" }
      } },
    execution: { type: "object", title: "执行参数", "x-requires-restart": false,
      required: ["goal_max_failures", "max_tool_calls_per_round", "repeatable_tools"], properties: {
        max_tool_calls_per_round: { type: "integer", minimum: 1, title: "每轮工具调用上限" },
        repeatable_tools: { type: "array", title: "同轮可重复的 MCP 工具", items: { type: "string", minLength: 1, title: "工具名称" } },
        goal_max_failures: { type: "integer", minimum: 1, title: "Goal 累计失败上限", description: "失败次数" }
      } },
    llm: { type: "object", title: "模型设置", "x-requires-restart": false, required: ["profiles", "planning_model_id", "execution_model_id"], properties: {
      profiles: { type: "array", minItems: 1, title: "模型配置列表", items: { type: "object", required: ["id"], properties: {
        id: { type: "string", minLength: 1, title: "模型配置 ID" },
        protocol: { type: "string", enum: ["responses", "messages"], title: "模型协议" },
        request_parameters: { type: "object", title: "请求参数 JSON", "x-json-editor": true },
        api_key: { anyOf: [{ type: "string" }, { type: "null" }], format: "password", title: "模型令牌" }
      } } },
      planning_model_id: { type: "string", minLength: 1, title: "规划模型", "x-options-path": ["llm", "profiles"], "x-option-value": "id" },
      execution_model_id: { type: "string", minLength: 1, title: "执行模型", "x-options-path": ["llm", "profiles"], "x-option-value": "id" }
    } }
  }
};

function settingsResponse(version = "version-1", restartRequired = false) {
  return { version, restart_required: restartRequired, settings_schema: schema, settings: {
    data_dir: "./data", cors_origins: ["http://localhost:5173"], execution: { goal_max_failures: 10, max_tool_calls_per_round: 1, repeatable_tools: [] as string[] },
    capability_discovery_timeout_seconds: 120,
    planning: { max_cycles: 20, max_tool_calls_per_round: 4, model_response_max_attempts: 3, model_call_max_attempts: 3, tool_call_timeout_seconds: 120 }, llm: {
      profiles: [{ id: "model-a", protocol: "responses", api_key_configured: true }], planning_model_id: "model-a", execution_model_id: "model-a"
    }
  } };
}

let requests: { method: string; version: string; body: ReturnType<typeof settingsResponse>["settings"] }[];
let saveStatus = 200;
let currentSettings = settingsResponse();

beforeEach(() => {
  requests = [];
  saveStatus = 200;
  currentSettings = settingsResponse();
  vi.stubGlobal("AbortController", class { constructor() { return transferableAbortController(); } });
  vi.stubGlobal("AbortSignal", transferableAbortController().signal.constructor);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false, addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
    if (request.method === "GET") return Response.json(currentSettings);
    const command = await request.json();
    requests.push({ method: request.method, version: command.version, body: command.settings });
    if (saveStatus === 409) return Response.json({ code: "settings_version_conflict", message: "配置已更新，请重新加载后保存" }, { status: 409 });
    if (saveStatus === 422) return Response.json({ code: "validation_error", message: "配置校验失败", errors: [{ loc: ["execution", "goal_max_failures"], msg: "当前额度不合法" }] }, { status: 422 });
    currentSettings = settingsResponse("version-2", true);
    currentSettings.settings.data_dir = command.settings.data_dir;
    return Response.json(currentSettings);
  }));
});

afterEach(async () => {
  cleanup();
  await act(async () => { message.destroy(); await new Promise((resolve) => setTimeout(resolve, 0)); });
  vi.unstubAllGlobals();
});

function mountPage(queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })) {
  return render(<QueryClientProvider client={queryClient}><SettingsPage /></QueryClientProvider>);
}

it("renders backend labels, hides existing credentials and clears replacements after save", async () => {
  mountPage();
  expect(await screen.findByLabelText("数据目录")).toHaveValue("./data");
  const token = screen.getByLabelText("模型令牌");
  expect(token).toHaveValue("");
  expect(token).toHaveAttribute("placeholder", "已配置，留空保持不变");
  fireEvent.change(token, { target: { value: "typed-replacement" } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0]?.body.llm.profiles[0]).toEqual({ id: "model-a", protocol: "responses", request_parameters: {}, api_key: "typed-replacement" });
  expect(await screen.findByText("启动参数已经发生修改，请重启应用后生效")).toBeInTheDocument();
  await waitFor(() => expect(screen.getByLabelText("模型令牌")).toHaveValue(""));
});

it("blocks invalid numeric input using the backend schema", async () => {
  mountPage();
  const budget = await screen.findByLabelText("Goal 累计失败上限");
  fireEvent.change(budget, { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  expect(await screen.findByText(/必须大于等于 1/)).toBeInTheDocument();
  expect(requests).toHaveLength(0);
});

it("edits protocol parameters as JSON and saves the parsed object", async () => {
  mountPage();
  const editor = await screen.findByRole("textbox", { name: "请求参数 JSON" });
  for (const invalid of ["{", "[]", "null", '{"vendor":[1e999]}']) {
    fireEvent.change(editor, { target: { value: invalid } });
    fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
    expect(await screen.findByText(/有效的 JSON 对象/)).toBeInTheDocument();
    expect(editor).toHaveValue(invalid);
    expect(requests).toHaveLength(0);
  }
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "模型协议" }));
  fireEvent.click(await screen.findByText("messages", { selector: ".ant-select-item-option-content" }));
  const parameters = { thinking: { type: "adaptive" }, custom: [false, null, 0] };
  fireEvent.change(editor, { target: { value: JSON.stringify(parameters) } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await waitFor(() => expect(requests[0]?.body.llm.profiles[0]).toMatchObject({ protocol: "messages", request_parameters: parameters }));
});

it("focuses the first invalid field and retains unrelated errors during edits", async () => {
  mountPage();
  const planningBudget = await screen.findByLabelText("规划决策轮次上限");
  const goalBudget = screen.getByLabelText("Goal 累计失败上限");
  fireEvent.change(planningBudget, { target: { value: "0" } });
  fireEvent.change(goalBudget, { target: { value: "0" } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await waitFor(() => expect(planningBudget).toHaveFocus());
  expect(screen.getAllByText(/必须大于等于 1/)).toHaveLength(2);
  fireEvent.change(planningBudget, { target: { value: "5" } });
  expect(screen.getAllByText(/必须大于等于 1/)).toHaveLength(1);
  expect(goalBudget.closest(".ant-form-item")).toHaveTextContent("必须大于等于 1");
});

it("saves planning limits and directory discovery timeout independently", async () => {
  mountPage();
  expect(await screen.findByLabelText("规划决策轮次上限")).toHaveValue("20");
  fireEvent.change(screen.getByLabelText("规划决策轮次上限"), { target: { value: "12" } });
  fireEvent.change(screen.getByLabelText("规划每轮工具调用上限"), { target: { value: "2" } });
  fireEvent.change(screen.getByLabelText("规划连续纠错次数"), { target: { value: "2" } });
  fireEvent.change(screen.getByLabelText("规划模型传输尝试次数"), { target: { value: "4" } });
  fireEvent.change(screen.getByLabelText("规划工具交互超时"), { target: { value: "80" } });
  fireEvent.change(screen.getByLabelText("能力目录发现超时（秒）"), { target: { value: "45" } });
  fireEvent.change(screen.getByLabelText("每轮工具调用上限"), { target: { value: "4" } });
  fireEvent.click(screen.getByRole("button", { name: "新增同轮可重复的 MCP 工具" }));
  fireEvent.change(screen.getByLabelText("工具名称"), { target: { value: "fixture_inspect" } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0]?.body.planning).toEqual({ max_cycles: 12, max_tool_calls_per_round: 2, model_response_max_attempts: 2, model_call_max_attempts: 4, tool_call_timeout_seconds: 80 });
  expect(requests[0]?.body.capability_discovery_timeout_seconds).toBe(45);
  expect(requests[0]?.body.execution).toEqual({ goal_max_failures: 10, max_tool_calls_per_round: 4, repeatable_tools: ["fixture_inspect"] });
});

it("keeps the draft on version conflict and maps backend field errors", async () => {
  mountPage();
  const dataDirectory = await screen.findByLabelText("数据目录");
  fireEvent.change(dataDirectory, { target: { value: "Unsaved draft" } });
  saveStatus = 409;
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  expect(await screen.findByText("配置已更新，请重新加载后保存")).toBeInTheDocument();
  expect(dataDirectory).toHaveValue("Unsaved draft");
  await waitFor(() => expect(screen.getByRole("button", { name: "保存设置" })).not.toBeDisabled());
  saveStatus = 422;
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  expect(await screen.findByText("当前额度不合法")).toBeInTheDocument();
  expect(dataDirectory).toHaveValue("Unsaved draft");
});

it("adds and removes model groups without a sorting control", async () => {
  mountPage();
  await screen.findByLabelText("数据目录");
  fireEvent.click(screen.getByRole("button", { name: "新增模型配置列表" }));
  expect(screen.getAllByLabelText("模型配置 ID")).toHaveLength(2);
  fireEvent.change(screen.getAllByLabelText("模型配置 ID")[1]!, { target: { value: "model-b" } });
  fireEvent.click(screen.getAllByRole("button", { name: "删除模型配置列表" })[0]!);
  expect(screen.getAllByLabelText("模型配置 ID")).toHaveLength(1);
  expect(screen.getByLabelText("模型配置 ID")).toHaveValue("model-b");
});

it("loads the latest saved settings and version when returning to the page", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const page = mountPage(queryClient);
  fireEvent.change(await screen.findByLabelText("数据目录"), { target: { value: "Saved name" } });
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await screen.findByText("启动参数已经发生修改，请重启应用后生效");
  page.unmount();
  currentSettings = { ...currentSettings, version: "version-3", settings: { ...currentSettings.settings, data_dir: "Updated in another window" } };
  mountPage(queryClient);
  await waitFor(() => expect(screen.getByLabelText("数据目录")).toHaveValue("Updated in another window"));
  expect(screen.getByText("启动参数已经发生修改，请重启应用后生效")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[1]?.version).toBe("version-3");
  await waitFor(() => expect(screen.getByRole("button", { name: "保存设置" })).not.toBeDisabled());
});

it("keeps unsaved edits when a background query refreshes", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  mountPage(queryClient);
  fireEvent.change(await screen.findByLabelText("数据目录"), { target: { value: "Unsaved name" } });
  currentSettings = { ...currentSettings, settings: { ...currentSettings.settings, data_dir: "Server name" } };
  await act(() => queryClient.refetchQueries({ queryKey: $api.queryOptions("get", "/api/settings", {}).queryKey }));
  expect(screen.getByLabelText("数据目录")).toHaveValue("Unsaved name");
});

it("keeps unsaved edits when reloading fails", async () => {
  mountPage();
  fireEvent.change(await screen.findByLabelText("数据目录"), { target: { value: "Unsaved name" } });
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({ code: "internal_error", message: "加载暂时失败" }, { status: 500 }));
  fireEvent.click(screen.getByRole("button", { name: "重新加载" }));
  await screen.findByText("加载暂时失败");
  expect(screen.getByLabelText("数据目录")).toHaveValue("Unsaved name");
});

it("explains that a timed-out save may still succeed and preserves the draft", async () => {
  mountPage();
  fireEvent.change(await screen.findByLabelText("数据目录"), { target: { value: "Unsaved name" } });
  vi.mocked(fetch).mockRejectedValueOnce(new DOMException("The operation timed out.", "TimeoutError"));
  fireEvent.click(screen.getByRole("button", { name: "保存设置" }));
  await screen.findAllByText("保存结果尚未确认，请重新加载设置检查是否生效");
  expect(screen.getByLabelText("数据目录")).toHaveValue("Unsaved name");
});

it("marks startup list settings as requiring restart", async () => {
  mountPage();
  expect(await screen.findByRole("heading", { name: "允许的浏览器来源 重启生效" })).toBeInTheDocument();
});
