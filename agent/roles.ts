// The team's roles: what each may be offered, and the guard tokens they connect with.
// None of this is a control. The guard gives each token its own mapping and judges every call.

export const ORCHESTRATOR = "orchestrator";
export const DOCUMENT_READER = "document_reader";
export const ITEM_REVIEWER = "item_reviewer";
/** Checks a draft change before it is sent. The code asks it, never the orchestrator. */
export const VERIFIER = "verifier";
/** The sub-agents the orchestrator can ask. */
export const ASKED_ROLES = [DOCUMENT_READER, ITEM_REVIEWER] as const;
export const SUBAGENT_ROLES = [...ASKED_ROLES, VERIFIER] as const;
export const ROLES = [ORCHESTRATOR, ...SUBAGENT_ROLES] as const;

export type AskedRole = typeof ASKED_ROLES[number];
export type SubagentRole = typeof SUBAGENT_ROLES[number];
export type Role = typeof ROLES[number];

/** The names of the orchestrator's local tools, which ask a sub-agent. They are not guard tools. */
export const ASK_TOOL: Record<AskedRole, string> = {
  document_reader: "ask_document_reader",
  item_reviewer: "ask_item_reviewer",
};

/** The most a sub-agent's tool list may name. */
const SUBAGENT_CEILING: Record<SubagentRole, ReadonlySet<string>> = {
  document_reader: new Set(["read_document"]),
  item_reviewer: new Set(["get_policy", "get_demand_history", "get_inventory_position"]),
  verifier: new Set(["get_policy", "get_demand_history", "get_inventory_position"]),
};

export function byRole<T>(make: (role: Role) => T): Record<Role, T> {
  return Object.fromEntries(ROLES.map((role) => [role, make(role)])) as Record<Role, T>;
}

/** Why this role must not be given this list of tools, or null. */
export function toolListProblem(role: Role, tools: readonly string[]): string | null {
  const wrong = tools.filter((name) =>
    name.startsWith("ask_") ||
    (role === ORCHESTRATOR ? name === "read_document" : !SUBAGENT_CEILING[role].has(name))
  );
  return wrong.length === 0 ? null : `${role} may not be offered ${wrong.join(", ")}`;
}

/** One token for each role, or an error that names variables and never values. */
export function roleTokens(
  tokenEnvs: Record<Role, string>,
  env: Record<string, string | undefined>,
): Record<Role, string> {
  const tokens = byRole((role) => {
    const token = env[tokenEnvs[role]];
    if (!token || token.trim() === "") {
      throw new Error(`${tokenEnvs[role]} is not set, so ${role} has no token`);
    }
    return token;
  });
  for (const [index, role] of ROLES.entries()) {
    const same = ROLES.slice(index + 1).find((other) => tokens[other].trim() === tokens[role].trim());
    if (same) {
      throw new Error(`${tokenEnvs[role]} and ${tokenEnvs[same]} hold the same token`);
    }
  }
  return tokens;
}
