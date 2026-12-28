// How the tools word a hosted engine's refusals. Run after a build: node --test
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const SERVER = fileURLToPath(new URL("../dist/server.js", import.meta.url));
const REPLIES = {
  "/check": [429, { error: "This address has used its 10 free documents for today" }, { "Retry-After": "19500" }],
  "/attest-delivery": [429, { error: "This address has used its 10 free documents for today." }, { "Retry-After": "3000" }],
  "/verify": [429, { error: "rate limited, try again in a minute" }, {}],
  "/extract": [402, { error: "payment required", accepts: [{ amount: "5000", network: "base" }] }, {}],
  "/resolve": [500, { error: "boom" }, {}],
};

async function ask(calls) {
  const engine = createServer((req, res) => {
    const [status, body, headers] = REPLIES[req.url] ?? [200, { status: "ok" }, {}];
    req.resume();
    res.writeHead(status, { "content-type": "application/json", ...headers });
    res.end(JSON.stringify(body));
  });
  engine.listen(0, "127.0.0.1");
  await once(engine, "listening");
  const child = spawn(process.execPath, [SERVER], {
    env: { ...process.env, GROUNDCHECK_ENGINE_URL: `http://127.0.0.1:${engine.address().port}`, GROUNDCHECK_NO_SPAWN: "1" },
    stdio: ["pipe", "pipe", "ignore"],
  });
  const waiting = new Map();
  let buffer = "";
  child.stdout.on("data", (chunk) => {
    buffer += chunk;
    for (let end; (end = buffer.indexOf("\n")) >= 0; buffer = buffer.slice(end + 1)) {
      const message = JSON.parse(buffer.slice(0, end));
      waiting.get(message.id)?.(message.result);
    }
  });
  const send = (message) => child.stdin.write(JSON.stringify({ jsonrpc: "2.0", ...message }) + "\n");
  const request = (id, method, params) => new Promise((resolve) => {
    waiting.set(id, resolve);
    send({ id, method, params });
  });
  try {
    await request(0, "initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "test", version: "1" } });
    send({ method: "notifications/initialized" });
    const out = [];
    for (const [i, [name, args]] of calls.entries()) out.push(await request(i + 1, "tools/call", { name, arguments: args }));
    return out;
  } finally {
    child.kill();
    engine.close();
  }
}

test("a used-up daily limit says so and when it ends, never that the engine is unreachable", async () => {
  const [check, attest, verify] = await ask([
    ["check_citations", { text: "Paris is in France." }],
    ["attest_delivery", { service: "x", responseText: "y", advertisedSchema: { type: "object" } }],
    ["verify_claim", { claim: "Paris is in France." }],
  ]);
  for (const result of [check, attest, verify]) {
    assert.equal(result.isError, true);
    assert.doesNotMatch(result.content[0].text, /unreachable|unverified|unverifiable/);
  }
  assert.match(check.content[0].text, /used its 10 free documents for today\. Free again in about 6 hours\./);
  assert.match(attest.content[0].text, /Free again in about 1 hour\./);
  assert.doesNotMatch(verify.content[0].text, /Free again/);
});

test("a payment offer and a broken engine keep their own words", async () => {
  const [extract, resolve] = await ask([
    ["extract_claims", { text: "Paris is in France." }],
    ["resolve_instrument", { query: "AAPL" }],
  ]);
  assert.equal(extract.isError, true);
  assert.match(extract.content[0].text, /\$0\.005 USDC per call/);
  assert.equal(extract.structuredContent.accepts[0].amount, "5000");
  assert.match(resolve.content[0].text, /engine 500/);
});
