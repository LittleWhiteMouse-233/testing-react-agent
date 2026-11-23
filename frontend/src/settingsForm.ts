import type { ErrorObject } from "ajv";
import type { ApiValidationError, SettingsResponse } from "./api/contracts";

export type SettingsDraft = ReturnType<typeof toSettingsDraft>;
export type SettingsPath = (string | number)[];

// The JSON Schema subset emitted by the backend's current configuration models.
export interface SettingsSchema {
  $ref?: string;
  $defs?: Record<string, SettingsSchema>;
  type?: string;
  title?: string;
  description?: string;
  properties?: Record<string, SettingsSchema>;
  required?: string[];
  propertyNames?: SettingsSchema;
  additionalProperties?: boolean | SettingsSchema;
  items?: SettingsSchema;
  anyOf?: SettingsSchema[];
  enum?: (string | number)[];
  default?: unknown;
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
  format?: string;
  "x-requires-restart"?: boolean;
  "x-options-path"?: string[];
  "x-option-value"?: string;
  "x-json-editor"?: boolean;
}

export function toSettingsDraft(response: SettingsResponse) {
  return { ...response.settings, llm: { ...response.settings.llm,
    profiles: response.settings.llm.profiles.map(({ api_key_configured, request_parameters, ...profile }) => ({
      ...profile, request_parameters: request_parameters && Object.keys(request_parameters).length ? JSON.stringify(request_parameters, null, 2) : ""
    }))
  } };
}

export function settingsFromDraft(draft: SettingsDraft) {
  return { ...draft, llm: { ...draft.llm, profiles: draft.llm.profiles.map((profile) => {
    const input = profile.request_parameters?.trim();
    let requestParameters: unknown = {};
    if (input) {
      try {
        requestParameters = JSON.parse(input, (_key, value: unknown) => {
          if (typeof value === "number" && !Number.isFinite(value)) throw new RangeError("JSON number out of range");
          return value;
        });
      }
      catch { requestParameters = input; } // The object schema locates invalid JSON at its editor.
    }
    return { ...profile, request_parameters: requestParameters };
  }) } };
}

export function resolveSettingsSchema(schema: SettingsSchema, root: SettingsSchema): SettingsSchema {
  const referenced = schema.$ref ? root.$defs?.[schema.$ref.split("/").at(-1)!] : undefined;
  const resolved = { ...referenced, ...schema };
  const nonNull = resolved.anyOf?.find((choice) => choice.type !== "null");
  return nonNull ? { ...resolveSettingsSchema(nonNull, root), ...resolved } : resolved;
}

export function settingsSchemaProperties(schema: SettingsSchema, root: SettingsSchema): Record<string, SettingsSchema> {
  if (schema.properties) return schema.properties;
  const keys = schema.propertyNames && resolveSettingsSchema(schema.propertyNames, root).enum;
  if (keys && typeof schema.additionalProperties === "object") {
    return Object.fromEntries(keys.map((key) => [String(key), { ...schema.additionalProperties as SettingsSchema, title: String(key) }]));
  }
  return {};
}

export function settingsValueAtPath(value: unknown, path: SettingsPath): unknown {
  return path.reduce<unknown>((parent, name) => {
    if (Array.isArray(parent) && typeof name === "number") return parent[name];
    return parent && typeof parent === "object" ? (parent as Record<string, unknown>)[name] : undefined;
  }, value);
}

export function settingsFieldErrors(errors: ApiValidationError[], path: SettingsPath): string[] {
  return errors.filter((error) => error.loc.length === path.length && error.loc.every((name, index) => name === path[index])).map((error) => error.msg);
}

export function settingsSchemaErrors(errors: ErrorObject[] | null | undefined): ApiValidationError[] {
  return (errors ?? []).filter((error) => !["anyOf", "if", "not"].includes(error.keyword)).map((error) => {
    const loc: SettingsPath = error.instancePath.split("/").slice(1).map((part) => {
      const name = part.replace(/~1/g, "/").replace(/~0/g, "~");
      return /^\d+$/.test(name) ? Number(name) : name;
    });
    if (error.keyword === "required") loc.push(String(error.params.missingProperty));
    const messages: Record<string, string> = {
      minimum: `必须大于等于 ${error.params.limit}`,
      maximum: `必须小于等于 ${error.params.limit}`,
      exclusiveMinimum: `必须大于 ${error.params.limit}`,
      minLength: `至少填写 ${error.params.limit} 个字符`,
      minItems: `至少保留 ${error.params.limit} 项`,
      required: "请填写此项",
      type: loc.at(-1) === "request_parameters" ? "请输入有效的 JSON 对象" : loc.at(-1) === "protocol" ? "请选择模型协议" : "类型不正确",
      propertyNames: `请求字段 ${error.params.propertyName} 由应用管理`,
      enum: "请选择有效选项"
    };
    return { loc, msg: messages[error.keyword] ?? error.message ?? "配置不合法" };
  });
}
