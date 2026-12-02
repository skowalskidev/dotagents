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

// Reads the file now and again on every change in its folder, so an edit or removal shows at once.
export function watchRoles({ home, readTextFile, watchFolder }, set) {
  const dir = home() + ROLES_DIR;
  (async () => {
    for (;;) {
      let text = null;
      try { text = await readTextFile(dir + "/agent_roles.json"); } catch {}
      set(parseRoles(text));
      try { await watchFolder(dir); } catch { set([]); return; }
    }
  })();
}
