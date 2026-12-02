// Agent roles (Orchestrator, Reviewer) from the config's one source, contracts/agent_roles.json.
// Pure, so it runs under node for the test; the mods pass Herdr's functions in.
export const ROLES_DIR = "/.agents/contracts";

// A missing, empty or broken file means no roles, never the last ones seen.
export function parseRoles(text) {
  try {
    const list = JSON.parse(text ?? "{}").roles;
    return Array.isArray(list) ? list.filter(r => typeof r?.role === "string" && typeof r?.space === "string") : [];
  } catch { return []; }
}

// Only a space named exactly as a role's space has that role; everything else is a worker (null).
export function roleFor(roles, spaceName) {
  return roles.find(r => r.space === spaceName)?.role ?? null;
}

// Reads the roles now. Mods call it from init inside cx.spawn (Herdr: host calls belong in init).
export async function readRoles({ home, readTextFile }) {
  try { return parseRoles(await readTextFile(home() + ROLES_DIR + "/agent_roles.json")); } catch { return []; }
}

// Reads the roles now and again on every change in their folder, calling set() each time, so an edit or
// a removal shows at once. Run it in init: cx.spawn(async (cx) => followRoles(api, r => {...; cx.notify(); })).
export async function followRoles(api, set) {
  for (;;) {
    set(await readRoles(api));
    try { await api.watchFolder(api.home() + ROLES_DIR); } catch { set([]); return; }
  }
}

// Who pings Simon: a top-level agent (no parent terminal) in a role's space. Sub-agents a role agent
// starts share its space but are workers. With no roles file every top-level agent pings, as stock Herdr.
export function pings(roles, agent, children) {
  if (!agent || children.has(agent.address)) return false;
  return roles.length === 0 || roleFor(roles, agent.space_name) !== null;
}

// A status change worth a ping, as Herdr itself sounds one: the agent finished while the person wasn't
// looking (done) or needs them (blocked). A finish they watched (working -> idle) stays quiet, as in Herdr.
export function pingFor(before, now) {
  if (now === "blocked" && before !== "blocked") return "blocked";
  if (now === "done" && before !== "done") return "done";
  return null;
}
