// Standalone MCP stdio handshake check for `bin/dsh-transcad.mjs serve`.
// Usage: node test/serve-handshake.mjs [full|search]
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const mode = (process.argv[2] || "full").toLowerCase();
const expected = mode === "search" ? 4 : 53;

const child = spawn(process.execPath, [path.join(root, "bin", "dsh-transcad.mjs"), "serve"], {
  stdio: ["pipe", "pipe", "pipe"],
  windowsHide: true,
  env: { ...process.env, TRANSCAD_DISCOVERY: mode },
});

let buf = "";
let stderr = "";
const got = [];
const timer = setTimeout(() => {
  child.kill();
  console.error(`handshake timed out (${mode}); stderr: ${stderr}`);
  process.exit(1);
}, 25000);

child.stderr.on("data", (d) => {
  stderr += d.toString();
});
child.stdout.setEncoding("utf8");
child.stdout.on("data", (chunk) => {
  buf += chunk;
  let at;
  while ((at = buf.indexOf("\n")) !== -1) {
    const raw = buf.slice(0, at).trim();
    buf = buf.slice(at + 1);
    if (!raw) continue;
    got.push({ raw, msg: JSON.parse(raw) });
    if (got.length === 2) {
      clearTimeout(timer);
      const tools = got[1].msg.result.tools;
      const bytes = Buffer.byteLength(got[1].raw, "utf8");
      console.log(`transcad (${mode}): ${tools.length} tool(s), tools/list ${bytes} bytes`);
      child.stdin.end();
      child.kill();
      if (tools.length !== expected) {
        console.error(`expected ${expected} tools, got ${tools.length}`);
        process.exit(1);
      }
      process.exit(0);
    }
  }
});

child.stdin.write(
  JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2024-11-05", capabilities: {}, clientInfo: { name: "handshake", version: "1" } },
  }) + "\n",
);
child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }) + "\n");
