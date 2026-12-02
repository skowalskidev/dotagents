// node dotfiles/herdr-app/mods/roles.test.mjs: only a role's exact space gets its mark; a changed or removed
// roles file drops the old marks (the fix for workers keeping crowns and eyes after a test mapping was removed).
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync, watch } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { parseRoles, roleFor, followRoles, readRoles, pings, pingFor, ROLES_DIR } from "./roles.js";

setTimeout(() => { console.error("roles.test: no roles update within 5 s (stale roles kept?)"); process.exit(1); }, 5000).unref();

const here = dirname(fileURLToPath(import.meta.url));
const real = parseRoles(readFileSync(join(here, "../../../contracts/agent_roles.json"), "utf8"));
const workers = ["SRE walk fix", "Tabs pill fix", "Belt prep #1557", "orchestrator", "Orchestrator 2", "Reviewer queue", ""];
assert.equal(roleFor(real, "Orchestrator"), "orchestrator");
assert.equal(roleFor(real, "Reviewer"), "reviewer");
for (const w of workers) assert.equal(roleFor(real, w), null, `worker ${JSON.stringify(w)} got a role`);
// The same lookup decides the Team section and who pings (simon-agents, simon-toast): a worker never does.
assert.equal(roleFor(real, undefined), null, "a toast for an unknown agent must stay quiet");
// A role with no space of its own (the worker row) marks nothing.
assert.deepEqual(parseRoles('{"roles":[{"role":"worker","space":null},{"role":"reviewer","space":"Reviewer"}]}').map((r) => r.role), ["reviewer"]);
for (const bad of [null, "", "{", "[]", '{"roles":{}}', '{"roles":[{"role":1,"space":"SRE walk fix"}]}'])
  assert.deepEqual(parseRoles(bad), [], `bad file ${bad}`);

// Who pings: a role space's top-level agent; its sub-agents and every worker stay quiet; no roles file
// means stock Herdr (everyone pings). The fix for a missing roles file silencing everything.
const kids = new Set(["t3b"]);
assert.equal(pings(real, { address: "t34", space_name: "Reviewer" }, kids), true);
assert.equal(pings(real, { address: "t3b", space_name: "Reviewer" }, kids), false, "a Reviewer sub-agent is a worker");
assert.equal(pings(real, { address: "t9", space_name: "SRE walk fix" }, kids), false);
assert.equal(pings([], { address: "t9", space_name: "SRE walk fix" }, kids), true, "no roles file: stock Herdr");
assert.equal(pingFor("working", "idle"), null, "a finish Simon watched stays quiet, as in Herdr");
assert.equal(pingFor("working", "done"), "done");
assert.equal(pingFor("working", "blocked"), "blocked");
assert.equal(pingFor("idle", "idle"), null);
assert.equal(pingFor("done", "idle"), null, "looking at a done agent is not a new ping");

// followRoles re-reads on change and forgets roles when the file goes away.
const home = mkdtempSync(join(tmpdir(), "roles-"));
const dir = home + ROLES_DIR; mkdirSync(dir, { recursive: true });
const file = join(dir, "agent_roles.json");
writeFileSync(file, '{"roles":[{"role":"reviewer","space":"Tabs pill fix"}]}');
const api = {
  home: () => home,
  readTextFile: async p => { try { return readFileSync(p, "utf8"); } catch { return null; } },
  watchFolder: p => new Promise(res => { const w = watch(p, () => { w.close(); res([]); }); }),
};
const seen = [];
const next = () => new Promise(res => { const n = seen.length; const t = setInterval(() => { if (seen.length > n) { clearInterval(t); res(seen.at(-1)); } }, 10); });
let wait = next();
followRoles(api, r => seen.push(r));
assert.equal(roleFor(await wait, "Tabs pill fix"), "reviewer");
assert.equal(roleFor(await readRoles(api), "Tabs pill fix"), "reviewer", "readRoles reads the file once");
wait = next(); rmSync(file);
assert.equal(roleFor(await wait, "Tabs pill fix"), null, "a removed file must clear the marks");
rmSync(home, { recursive: true });
console.log("roles.test: all passed");
process.exit(0);
