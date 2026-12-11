import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CLI = path.join(ROOT, "bin", "dsh-transcad.mjs");

function mcpRoundtrip(extraEnv, requests) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [CLI, "serve"], {
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
      env: { ...process.env, ...extraEnv },
    });
    let buf = "";
    let stderr = "";
    const responses = [];
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`timeout; stderr=${stderr}`));
    }, 25000);

    child.stderr.on("data", (d) => {
      stderr += d.toString();
    });
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      buf += chunk;
      let idx;
      while ((idx = buf.indexOf("\n")) !== -1) {
        const raw = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!raw) continue;
        responses.push({ raw, parsed: JSON.parse(raw) });
        if (responses.length >= requests.length) {
          clearTimeout(timer);
          child.stdin.end();
          child.kill();
          resolve(responses);
        }
      }
    });
    for (const r of requests) {
      child.stdin.write(JSON.stringify(r) + "\n");
    }
  });
}

test("TRANSCAD_DISCOVERY=search exposes 4 entry tools and cuts tools/list payload by >80%", async () => {
  const initReq = {
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2024-11-05", capabilities: {}, clientInfo: { name: "test", version: "1" } },
  };
  const listReq = { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} };

  const fullRes = await mcpRoundtrip({ TRANSCAD_DISCOVERY: "full" }, [initReq, listReq]);
  const fullTools = fullRes[1].parsed.result.tools;
  const fullBytes = Buffer.byteLength(fullRes[1].raw, "utf8");
  assert.equal(fullTools.length, 53);

  const searchRes = await mcpRoundtrip({ TRANSCAD_DISCOVERY: "search" }, [
    initReq,
    listReq,
    { jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "tc_search_tools", arguments: { query: "矩阵" } } },
    { jsonrpc: "2.0", id: 4, method: "tools/call", params: { name: "tc_describe_tool", arguments: { name: "tc_analysis" } } },
    { jsonrpc: "2.0", id: 5, method: "tools/call", params: { name: "tc_call_tool", arguments: { name: "tc_inspect", arguments: {} } } },
  ]);
  const searchTools = searchRes[1].parsed.result.tools;
  const searchBytes = Buffer.byteLength(searchRes[1].raw, "utf8");
  assert.equal(searchTools.length, 4);
  assert.ok(searchBytes < fullBytes * 0.2, `expected >80% reduction: search=${searchBytes}B vs full=${fullBytes}B`);

  const searchPayload = JSON.parse(searchRes[2].parsed.result.content[0].text);
  assert.equal(searchPayload.ok, true);
  assert.ok(searchPayload.tools.some((t) => t.name.startsWith("tc_matrix_")));

  const descPayload = JSON.parse(searchRes[3].parsed.result.content[0].text);
  assert.equal(descPayload.ok, true);
  assert.ok(descPayload.inputSchema.properties.method);

  const callPayload = JSON.parse(searchRes[4].parsed.result.content[0].text);
  assert.equal(callPayload.ok, true);
  assert.ok(callPayload.capabilities);
});
