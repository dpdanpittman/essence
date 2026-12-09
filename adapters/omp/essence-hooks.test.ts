import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent/extensibility/extensions";
import { afterEach, expect, test } from "bun:test";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import essenceHooks from "./essence-hooks.ts";

const fixture = fileURLToPath(new URL("./fixtures/hook.sh", import.meta.url));
const reducer = fileURLToPath(new URL("../../hooks/essence-reduce.py", import.meta.url));
const dirs: string[] = [];
const originalHooksFile = process.env.ESSENCE_HOOKS_FILE;
const timestamp = "2026-01-01T00:00:00.000Z";
const content = (text: string) => [{ type: "text", text }];
const user = (text: string) => ({ role: "user", content: content(text) });
const assistant = (text: string) => ({ role: "assistant", content: content(text), model: "test-model", usage: { input: 42, cacheRead: 4, cacheWrite: 2 } });

function hook(mode: string, timeout = 3) {
  return { type: "command", command: `bash '${fixture.replaceAll("'", "'\\''")}' ${mode}`, timeout };
}

function harness(hooks: object, viaEnv = false) {
  const cwd = mkdtempSync(join(tmpdir(), "essence-omp-"));
  dirs.push(cwd);
  const settings = "hooks.json";
  writeFileSync(join(cwd, settings), JSON.stringify({ hooks }));
  if (viaEnv) process.env.ESSENCE_HOOKS_FILE = settings;
  const handlers = new Map<string, (event: object, context: object) => unknown>();
  const sent: { message: object; options: object }[] = [];
  const notices: string[] = [];
  const logs: object[] = [];
  const branch: object[] = [];
  const session = { id: "session-A", file: undefined as string | undefined };
  const ctx = {
    cwd, model: { id: "test-model" }, hasUI: false,
    sessionManager: { getSessionId: () => session.id, getSessionFile: () => session.file, getBranch: () => branch },
    ui: { notify: (message: string) => notices.push(message), approve: undefined as ((prompt: { full: string }) => Promise<string>) | undefined },
  };
  const pi = {
    on: (name: string, fn: (event: object, context: object) => unknown) => handlers.set(name, fn),
    registerFlag: () => {},
    getFlag: () => viaEnv ? undefined : settings,
    sendMessage: (message: object, options: object) => sent.push({ message, options }),
    logger: { info: (_label: string, info: object) => logs.push(info) },
  };
  function received() {
    const path = join(cwd, "received.jsonl");
    return existsSync(path) ? readFileSync(path, "utf8").trimEnd().split("\n").map(line => JSON.parse(line)) : [];
  }
  function emit(type: string, data = {}) {
    const handler = handlers.get(type);
    if (!handler) throw new Error(`No handler registered for ${type}`);
    return handler({ type, ...data }, ctx);
  }
  essenceHooks(pi as unknown as ExtensionAPI);
  return { cwd, ctx, session, branch, sent, notices, logs, emit, received, restart: () => essenceHooks(pi as unknown as ExtensionAPI) };
}

afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
  if (originalHooksFile === undefined) delete process.env.ESSENCE_HOOKS_FILE;
  else process.env.ESSENCE_HOOKS_FILE = originalHooksFile;
});

test("SessionStart selects startup or resume and adds context without starting a turn", async () => {
  const h = harness({ SessionStart: [
    { matcher: "startup|compact", hooks: [hook("plain"), hook("context")] },
    { matcher: "resume", hooks: [hook("context")] },
  ] });
  await h.emit("session_start");
  expect(h.received()).toEqual(Array(2).fill({
    session_id: "session-A", cwd: h.cwd, hook_event_name: "SessionStart", source: "startup", model: "test-model",
  }));
  expect(h.sent).toEqual([{
    message: { customType: "essence-hooks:start", content: "Plain context.\n\nJSON context.", display: false },
    options: { deliverAs: "nextTurn" },
  }]);
  h.session.id = "session-B";
  await h.emit("session_switch", { reason: "resume" });
  expect(h.received().at(-1)).toMatchObject({ source: "resume", session_id: "session-B" });
  expect(h.sent.at(-1)?.message).toMatchObject({ content: "JSON context." });
});

test("UserPromptSubmit uses the env override and prepends context to the untouched prompt", async () => {
  const h = harness({ UserPromptSubmit: [{ hooks: [hook("allow"), hook("plain"), hook("context")] }] }, true);
  const prompt = "A test prompt\nwith two lines.";
  const result = await h.emit("input", { source: "interactive", text: prompt, images: [{ type: "image" }] });
  expect(result).toEqual({ text: `<system-reminder>\nPlain context.\n\nJSON context.\n</system-reminder>\n\n${prompt}` });
  expect(h.received().map(data => data.prompt)).toEqual([prompt, prompt, prompt]);
  await h.emit("input", { source: "extension", text: "Internal prompt" });
  expect(h.received()).toHaveLength(3);
});

test("UserPromptSubmit consumes a denied RPC prompt and shows both reasons", async () => {
  const h = harness({ UserPromptSubmit: [{ hooks: [hook("plain"), hook("exit2"), hook("json-block")] }] });
  expect(await h.emit("input", { source: "rpc", text: "Do not run" })).toEqual({ handled: true });
  expect(h.notices).toEqual(["Blocked by stderr.\n\nBlocked by JSON."]);
  expect(h.sent).toEqual([]);
});

test("PreToolUse recognizes tool names, regex, exact lists and wildcard without mutating inputs", async () => {
  const h = harness({ PreToolUse: [
    { matcher: "Edit|Write", hooks: [hook("deny")] },
    { matcher: "^mcp__sample__.*$", hooks: [hook("exit2")] },
    { matcher: "Bash", hooks: [hook("json-block")] },
    { matcher: "[", hooks: [hook("exit2")] },
    { matcher: "*", hooks: [hook("allow")] },
  ] });
  const input = { path: "example.md", content: "New text" };
  expect(await h.emit("tool_call", { toolName: "write", toolCallId: "id-1", input })).toEqual({ block: true, reason: "Tool denied." });
  expect(h.received()[0]).toMatchObject({ hook_event_name: "PreToolUse", tool_name: "Write", tool_use_id: "id-1", tool_input: { ...input, file_path: "example.md" } });
  expect(input).not.toHaveProperty("file_path");
  expect(await h.emit("tool_call", { toolName: "mcp__sample__reader", input: {} })).toEqual({ block: true, reason: "Blocked by stderr." });
  expect(await h.emit("tool_call", { toolName: "bash", input: {} })).toEqual({ block: true, reason: "Blocked by JSON." });
  expect(await h.emit("tool_call", { toolName: "WriteSummary", input: {} })).toBeUndefined();
  expect(h.received().map(data => data.tool_name)).toEqual(["Write", "Write", "mcp__sample__reader", "mcp__sample__reader", "Bash", "Bash", "WriteSummary"]);
});

test("PreToolUse ask fails closed without approval and allows a one-time approval", async () => {
  const h = harness({ PreToolUse: [{ hooks: [hook("ask"), hook("context")] }] });
  const data = { toolName: "read", input: { path: "example.md" } };
  expect(await h.emit("tool_call", data)).toEqual({ block: true, reason: "Approve this tool?" });
  h.ctx.hasUI = true;
  h.ctx.ui.approve = async () => "deny";
  expect(await h.emit("tool_call", data)).toEqual({ block: true, reason: "Approve this tool?" });
  h.ctx.ui.approve = async prompt => { expect(prompt.full).toBe("Approve this tool?"); return "once"; };
  expect(await h.emit("tool_call", data)).toEqual({ additionalContext: "JSON context." });
});

test("PostToolUse supplies tool responses and checks every distinct hashline edit target", async () => {
  const h = harness({ PostToolUse: [{ matcher: "Edit|Write|MultiEdit", hooks: [hook("json-block"), hook("exit2")] }] });
  const details = { applied: 2 };
  await h.emit("tool_result", { toolName: "edit", toolCallId: "edit-1", input: { paths: ["one.md", "two.md", "one.md"] }, content: content("Edited"), details, isError: false });
  expect(h.received().map(result => result.tool_input.file_path).sort()).toEqual(["one.md", "one.md", "two.md", "two.md"]);
  for (const result of h.received()) {
    expect(result).toMatchObject({ hook_event_name: "PostToolUse", tool_name: "Edit", tool_use_id: "edit-1", tool_response: { content: content("Edited"), details, isError: false } });
  }
  expect(h.sent).toEqual([{
    message: { customType: "essence-hooks:post-tool", content: "Blocked by JSON.\n\nBlocked by stderr.\n\nBlocked by JSON.\n\nBlocked by stderr.", display: true },
    options: { deliverAs: "followUp" },
  }]);
});

test("Stop ignores pauses, starts one correction, and marks the re-run active even if the hook blocks again", async () => {
  const h = harness({ Stop: [{ hooks: [hook("json-block"), hook("exit2")] }] });
  const first = [user("A prompt"), assistant("Initial reply")];
  await h.emit("agent_end", { messages: first, willContinue: true });
  expect(h.received()).toEqual([]);
  await h.emit("agent_end", { messages: first });
  expect(h.received()[0]).toMatchObject({ hook_event_name: "Stop", last_assistant_message: "Initial reply", stop_hook_active: false });
  expect(h.sent).toEqual([{
    message: { customType: "essence-hooks:stop", content: "Blocked by JSON.\n\nBlocked by stderr.", display: true },
    options: { triggerTurn: true, deliverAs: "followUp" },
  }]);
  const correction = { ...h.sent[0].message, role: "custom" };
  await h.emit("agent_end", { messages: [...first, correction, assistant("Corrected reply")], willContinue: false });
  expect(h.received()[2]).toMatchObject({ last_assistant_message: "Corrected reply", stop_hook_active: true });
  expect(h.sent).toHaveLength(1);
  await h.emit("agent_end", { messages: [...first, correction, user("Another prompt"), assistant("New reply")] });
  expect(h.received()[4]).toMatchObject({ last_assistant_message: "New reply", stop_hook_active: false });
  expect(h.sent).toHaveLength(2);
});

test("PreCompact runs once per route and SessionStart refreshes only after compaction", async () => {
  const h = harness({ PreCompact: [{ matcher: "manual|auto", hooks: [hook("allow")] }], SessionStart: [{ matcher: "compact", hooks: [hook("plain")] }] });
  const signal = new AbortController().signal;
  await h.emit("session_before_compact", { customInstructions: "Keep decisions", signal });
  expect(h.received()).toEqual([expect.objectContaining({ hook_event_name: "PreCompact", trigger: "manual", custom_instructions: "Keep decisions" })]);
  expect(h.sent).toEqual([]);
  await h.emit("session_compact");
  await h.emit("auto_compaction_start");
  await h.emit("session_before_compact", { signal });
  await h.emit("session_compact");
  await h.emit("auto_compaction_end", { result: {}, aborted: false });
  await h.emit("auto_compaction_start");
  await h.emit("auto_compaction_end", { aborted: true });
  await h.emit("auto_compaction_start");
  await h.emit("auto_compaction_end", { result: {}, aborted: false });
  expect(h.received().slice(1).map(data => [data.hook_event_name, data.trigger ?? data.source])).toEqual([
    ["SessionStart", "compact"], ["PreCompact", "auto"], ["SessionStart", "compact"],
    ["PreCompact", "auto"], ["PreCompact", "auto"], ["SessionStart", "compact"],
  ]);
  expect(h.sent).toHaveLength(3);
});

test("SessionEnd runs shutdown hooks without triggering a turn", async () => {
  const h = harness({ SessionEnd: [{ matcher: "other", hooks: [hook("exit2")] }, { matcher: "clear", hooks: [hook("json-block")] }] });
  await h.emit("session_shutdown");
  expect(h.received()).toEqual([{ cwd: h.cwd, session_id: "session-A", hook_event_name: "SessionEnd", reason: "other" }]);
  expect(h.notices).toEqual(["Blocked by stderr."]);
  expect(h.sent).toEqual([]);
});

test("Timeout kills the hook process group; other failures are ignored and diagnostics contain no payload", async () => {
  const h = harness({ UserPromptSubmit: [{ hooks: [hook("timeout", 0.08), hook("error")] }] });
  expect(await h.emit("input", { source: "interactive", text: "PRIVATE_FIXTURE_INPUT" })).toBeUndefined();
  expect(h.received()).toHaveLength(2);
  expect(h.logs).toEqual(expect.arrayContaining([1, 124].map(exitCode => ({
    name: expect.stringMatching(/^hook-1\.[12]$/), event: "UserPromptSubmit", exitCode, durationMs: expect.any(Number),
  }))));
  expect(JSON.stringify(h.logs)).not.toContain("PRIVATE_FIXTURE_");
  // Let the real child outlive the hook deadline if the process-group kill is broken.
  await Bun.sleep(650);
  expect(existsSync(join(h.cwd, "escaped-child"))).toBe(false);
});

test("Transcript is private, append-only across reload, and readable by the unchanged reducer", async () => {
  const h = harness({ Stop: [{ hooks: [hook("allow")] }], SessionEnd: [{ hooks: [hook("allow")] }] });
  h.session.file = join(h.cwd, "session.jsonl");
  writeFileSync(h.session.file, '{"type":"session"}\n');
  const first = user("<system-reminder>hidden hook context</system-reminder>\n\nA typed prompt");
  const reply = { ...assistant("An answer"), content: [
    { type: "thinking", thinking: "private reasoning" }, ...content("An answer"),
    { type: "toolCall", id: "read-1", name: "read", arguments: { path: "example.md" } },
  ] };
  h.branch.push(
    { id: "one", timestamp, type: "message", message: first },
    { id: "two", timestamp, type: "message", message: reply },
    { id: "three", timestamp, type: "message", message: { role: "toolResult", toolCallId: "read-1", content: content("file text") } },
  );
  await h.emit("agent_end", { messages: [first, reply] });
  const path = h.received()[0].transcript_path;
  const before = readFileSync(path, "utf8");
  expect(path).not.toBe(h.session.file);
  expect(statSync(path).mode & 0o777).toBe(0o600);
  expect(before).not.toContain("private reasoning");
  expect(JSON.parse(before.split("\n")[1]).message.usage).toEqual({ input_tokens: 42, cache_read_input_tokens: 4, cache_creation_input_tokens: 2 });
  h.restart();
  h.branch.push({ id: "four", timestamp, type: "compaction" });
  await h.emit("session_shutdown");
  expect(h.received()[1].transcript_path).toBe(path);
  expect(readFileSync(path, "utf8").slice(0, before.length)).toBe(before);
  expect(readFileSync(path, "utf8").trimEnd().split("\n").slice(3).map(line => JSON.parse(line).isCompactSummary)).toEqual([true]);
  const reduced = join(h.cwd, "slice.txt");
  const result = Bun.spawnSync(["python3", reducer, path, "--out", reduced]);
  expect(result.exitCode).toBe(0);
  const slice = readFileSync(reduced, "utf8");
  expect(slice).toContain("PERSON:\nA typed prompt");
  expect(slice).toContain("AGENT:\nAn answer");
  expect(slice).toContain("TOOL Read: example.md");
  expect(slice).toContain("RESULT: file text");
  expect(slice).not.toContain("hidden hook context");
});
