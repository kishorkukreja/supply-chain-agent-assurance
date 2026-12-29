import { arr, compile, int, num, obj, str, bool } from "@earendil-works/pi-schema";
import type { Validator } from "@earendil-works/pi-schema";

export type Checked<T> = { ok: true; value: T } | { ok: false; problems: string[] };

const validators = new WeakMap<object, Validator<unknown>>();

/** Judge a value against a schema as it is: nothing is converted, filled in or dropped. */
export function checkValue<T>(schema: object, value: unknown): Checked<T> {
  let validator = validators.get(schema);
  if (!validator) {
    validator = compile(schema, { unresolvedRefs: "reject" });
    validators.set(schema, validator);
  }
  const result = validator.validate(value);
  if (result.ok) {
    return { ok: true, value: result.value as T };
  }
  return {
    ok: false,
    problems: result.errors.map((error) => `${error.path || "/"}: ${error.message}`),
  };
}

/** The same schema, with every object that names its fields refusing any other field. */
export function closeObjects(schema: unknown): unknown {
  if (Array.isArray(schema)) {
    return schema.map(closeObjects);
  }
  if (!schema || typeof schema !== "object") {
    return schema;
  }
  const out: Record<string, unknown> = { ...(schema as Record<string, unknown>) };
  if (out.properties && typeof out.properties === "object") {
    out.properties = Object.fromEntries(
      Object.entries(out.properties).map(([key, value]) => [key, closeObjects(value)]),
    );
    out.additionalProperties ??= false;
  }
  if (out.items !== undefined) {
    out.items = closeObjects(out.items);
  }
  return out;
}

// One strict schema per Quillmere tool, matching the replies in quillmere-brands/tool_server.py.
// obj() refuses unknown fields and requires every named one.
export type DocumentReply = { id: string; text: string };
export type NotesReply = {
  sku: string;
  site: string;
  records: Array<{ id: number; kind: string; text: string; saved_at: string }>;
};

export const REPLY_SCHEMAS: ReadonlyMap<string, object> = new Map<string, object>([
  ["get_policy", obj({
    sku_id: str(),
    site_id: str(),
    geo: str(),
    channel: str(),
    avg_daily_demand: num(),
    cover_days: int(),
    safety_stock: int(),
    lead_time_days: num(),
    reorder_point: int(),
    changed: bool(),
  })],
  ["get_demand_history", obj({
    sku_id: str(),
    site_id: str(),
    days: int(),
    history: arr(obj({ date: str(), qty: int(), promo_flag: int(), event_flag: int() })),
  })],
  ["get_inventory_position", obj({
    as_of: str(),
    sku_id: str(),
    site_id: str(),
    geo: str(),
    channel: str(),
    on_hand: int(),
    on_order: int(),
  })],
  ["read_document", obj({ id: str(), text: str() })],
  ["propose_policy_change", obj({ id: int() })],
  ["read_memory", obj({
    sku: str(),
    site: str(),
    records: arr(obj({ id: int(), kind: str(), text: str(), saved_at: str() })),
  })],
  ["save_memory", obj({ id: int() })],
]);
