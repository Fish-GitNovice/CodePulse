"""Phase 4 tests: syntax and behavioral contract checks for desktop_web/app.js."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import textwrap

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "src" / "codepulse" / "desktop_web" / "app.js"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def test_app_js_syntax_valid():
    node = _require_node()
    proc = subprocess.run([node, "--check", str(APP_JS)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_app_js_reconnect_races_permissions_protocol_and_raf_batching():
    node = _require_node()
    harness = textwrap.dedent(
        r"""
        const fs = require("fs");
        const vm = require("vm");
        const assert = require("assert");

        const appJsPath = process.argv[1];
        const source = fs.readFileSync(appJsPath, "utf8");

        class FakeClassList {
          constructor(el) { this.el = el; this.set = new Set(); }
          add(...cls) { cls.forEach((c) => this.set.add(c)); }
          remove(...cls) { cls.forEach((c) => this.set.delete(c)); }
          toggle(c, force) {
            if (force === undefined) {
              if (this.set.has(c)) { this.set.delete(c); return false; }
              this.set.add(c); return true;
            }
            if (force) this.set.add(c); else this.set.delete(c);
            return Boolean(force);
          }
          contains(c) { return this.set.has(c); }
        }

        class FakeElement {
          constructor(tag, id = "") {
            this.tagName = tag.toUpperCase();
            this.id = id;
            this.className = "";
            this.classList = new FakeClassList(this);
            this.dataset = {};
            this.style = {};
            this.children = [];
            this.parent = null;
            this.textContent = "";
            this._innerHTML = "";
            this.value = "";
            this.checked = false;
            this.disabled = false;
            this.title = "";
            this.scrollTop = 0;
            this.scrollHeight = 100;
            this.listeners = {};
          }
          set innerHTML(val) {
            this._innerHTML = String(val);
            this.children = [];
            // Simple parser for perm-card, actions, button, pre, span used in tests.
            if (this._innerHTML.includes('class="perm-actions"')) {
              const actions = new FakeElement("div");
              actions.className = "perm-actions";
              this.appendChild(actions);
            }
            if (this._innerHTML.includes("<pre>")) {
              const pre = new FakeElement("pre");
              this.appendChild(pre);
            }
            if (this._innerHTML.includes('class="tool-title"')) {
              const t = new FakeElement("span"); t.className = "tool-title";
              const s = new FakeElement("span"); s.className = "tool-status";
              const p = new FakeElement("pre");
              this.appendChild(t); this.appendChild(s); this.appendChild(p);
            }
            if (this._innerHTML === "") {
              this.textContent = "";
            }
          }
          get innerHTML() { return this._innerHTML; }
          appendChild(child) {
            child.parent = this;
            this.children.push(child);
            return child;
          }
          remove() {
            if (!this.parent) return;
            this.parent.children = this.parent.children.filter((c) => c !== this);
            this.parent = null;
          }
          addEventListener(name, fn) {
            (this.listeners[name] = this.listeners[name] || []).push(fn);
          }
          removeEventListener() {}
          setPointerCapture() {}
          closest() { return null; }
          querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
          querySelectorAll(sel) {
            const out = [];
            const walk = (node) => {
              for (const ch of node.children) {
                if (matchesSelector(ch, sel)) out.push(ch);
                walk(ch);
              }
            };
            walk(this);
            return out;
          }
        }

        function matchesSelector(el, sel) {
          if (sel === "button") return el.tagName === "BUTTON";
          if (sel === "pre") return el.tagName === "PRE";
          if (sel === ".copy-snippet") return el.className.split(/\s+/).includes("copy-snippet");
          if (sel === ".perm-card") return el.className.split(/\s+/).includes("perm-card");
          if (sel === ".perm-actions") return el.className.split(/\s+/).includes("perm-actions");
          if (sel === ".tool-title") return el.className.split(/\s+/).includes("tool-title");
          if (sel === ".tool-status") return el.className.split(/\s+/).includes("tool-status");
          if (sel === ".perm-card .perm-actions") {
            return el.className.split(/\s+/).includes("perm-actions")
              && Boolean(el.parent && el.parent.className.split(/\s+/).includes("perm-card"));
          }
          if (sel === ".msg-user[data-steering-pending='1']") {
            return el.className.split(/\s+/).includes("msg-user") && el.dataset.steeringPending === "1";
          }
          return false;
        }

        const elements = new Map();
        const getEl = (id) => {
          if (!elements.has(id)) elements.set(id, new FakeElement("div", id));
          return elements.get(id);
        };

        const body = new FakeElement("body");
        [
          "app", "toast", "connectionStatus", "runIndicator", "btnStop", "btnSend",
          "projectSelect", "modelSelect", "permModeSelect", "planModeToggle",
          "sessionList", "chatTitle", "transcript", "attachmentChips", "promptInput",
          "filePathLabel", "fileTree", "tabCode", "codeEditor", "codeDirtyDot",
          "btnSaveCode", "previewFrame", "previewUrlLabel", "tabPreview",
          "termOutput", "termStatusLabel", "termInput", "btnNewTask", "btnRefreshSessions",
          "sessionSearch", "btnRefreshFiles", "btnAttachImage", "imageFileInput",
          "tabFiles", "tabGit", "tabTerminal", "btnSwitchCode", "btnSwitchPreview",
          "btnCopyCode", "btnReloadPreview", "viewportPreset", "btnOpenExternal",
          "btnRefreshGit", "btnTermRestart", "btnTermClear", "btnTermCtrlC",
          "btnOpenSettings", "btnCloseSettings", "settingsModal", "providerForm",
          "btnToggleSidebar", "btnToggleWorkspace", "btnMaxWorkspace", "splitLeft",
          "splitRight", "viewFiles", "viewCode", "viewPreview", "viewGit", "viewTerminal",
          "previewControls", "gitFileList", "gitDiffView", "gitBranchLabel",
        ].forEach((id) => body.appendChild(getEl(id)));

        const doc = {
          getElementById: (id) => getEl(id),
          createElement: (tag) => new FakeElement(tag),
          querySelector: (sel) => body.querySelector(sel),
          querySelectorAll: (sel) => body.querySelectorAll(sel),
        };

        const fetchCalls = [];
        let fetchHandler = async (url) => ({
          ok: true,
          status: 200,
          json: async () => ({}),
          body: makeSseBody([]),
        });

        function makeSseBody(chunks) {
          const enc = new TextEncoder();
          let idx = 0;
          return {
            getReader() {
              return {
                async read() {
                  if (idx >= chunks.length) return { done: true, value: undefined };
                  const v = chunks[idx++];
                  if (typeof v === "function") return v();
                  return { done: false, value: enc.encode(v) };
                },
              };
            },
          };
        }

        const rafQueue = [];
        const timers = [];
        const context = {
          document: doc,
          window: { addEventListener() {}, innerWidth: 1200 },
          location: { hash: "#token=tok-1", pathname: "/", search: "" },
          history: { replaceState() {} },
          sessionStorage: {
            _m: new Map(),
            getItem(k) { return this._m.get(k) || null; },
            setItem(k, v) { this._m.set(k, v); },
          },
          navigator: {},
          AbortController,
          TextDecoder,
          TextEncoder,
          URLSearchParams,
          CSS: { escape: (s) => s },
          console,
          setTimeout: (fn, ms) => {
            const handle = { fn, ms, cleared: false };
            timers.push(handle);
            return handle;
          },
          clearTimeout: (handle) => { if (handle) handle.cleared = true; },
          requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
          cancelAnimationFrame: () => {},
          fetch: (url, opts) => {
            fetchCalls.push({ url, opts });
            return fetchHandler(url, opts);
          },
        };
        context.globalThis = context;
        vm.createContext(context);
        // Strip final auto loadBootstrap() call so tests drive flows deterministically.
        const patched = source.replace(/\nloadBootstrap\(\);\s*$/, "\n");
        vm.runInContext(
          patched +
            "\n;globalThis.__test = { state, openSession, sendPrompt, stopTurn, appendPermissionCard, expirePermissionCard, expireAllPendingPermissionCards, createStreamContext, handleAgentStreamFrame, parseSseBlocks, streamTerminal, attachSessionEvents, detachLocalStream };",
          context
        );
        const T = context.__test;
        const flushMicro = () => new Promise((r) => setImmediate(r));

        (async () => {
          // 1. Permission card dedupe, empty permission_id ignored, cancelled vs expired, ok===false re-enables.
          T.state.activeProject = "/proj";
          T.state.activeSessionId = "s1";
          T.state.activeRunId = "r1";
          T.appendPermissionCard({ permission_id: "p1", tool: "run", detail: "echo 1", options: ["allow_once", "deny"] });
          T.appendPermissionCard({ permission_id: "p1", tool: "run", detail: "echo 1", options: ["allow_once", "deny"] });
          T.appendPermissionCard({ permission_id: "p2", tool: "write", detail: "a.txt", options: ["allow_once", "deny"] });
          assert.strictEqual(doc.querySelectorAll(".perm-card").length, 2, "permission cards must be deduped");
          // Empty permission_id must NOT wipe other cards.
          T.expirePermissionCard("", "expired");
          assert.strictEqual(doc.querySelectorAll(".perm-card")[0].querySelector(".perm-actions").querySelectorAll("button").length, 2);
          T.expirePermissionCard("p1", "cancelled");
          assert.ok(doc.querySelectorAll(".perm-card")[0].querySelector(".perm-actions").innerHTML.includes("已取消"));
          assert.strictEqual(doc.querySelectorAll(".perm-card")[1].querySelector(".perm-actions").querySelectorAll("button").length, 2);
          T.expirePermissionCard("p2", "expired");
          assert.ok(doc.querySelectorAll(".perm-card")[1].querySelector(".perm-actions").innerHTML.includes("审批已超时"));

          // Double-click guard + ok:false handling on permission button.
          T.appendPermissionCard({ permission_id: "p3", tool: "run", detail: "ls", options: ["allow_once", "deny"] });
          const p3Actions = doc.querySelectorAll(".perm-card")[2].querySelector(".perm-actions");
          const p3Btn = p3Actions.querySelectorAll("button")[0];
          fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({ ok: false, error: "bad_state" }) });
          await p3Btn.onclick();
          assert.strictEqual(p3Btn.disabled, false, "ok:false must re-enable buttons");
          assert.ok(!p3Actions.innerHTML.includes("已选择"), "ok:false must not show selected");
          fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({ ok: true, decision: "allow_once" }) });
          await p3Btn.onclick();
          assert.ok(p3Actions.innerHTML.includes("已选择：允许一次"));

          // 2. rAF batching + full protocol handling (compact/plan/retry/usage reply_review/user_message dedupe).
          T.state.abortCtrl = new AbortController();
          const ctx = T.createStreamContext("s1", T.state.abortCtrl);
          let mdCalls = 0;
          const origMd = context.renderMarkdown;
          context.renderMarkdown = (s) => { mdCalls += 1; return origMd(s); };
          T.handleAgentStreamFrame("agent", { text: "Hel", run_id: "r1", seq: 1 }, 1, ctx);
          T.handleAgentStreamFrame("agent", { text: "lo", run_id: "r1", seq: 2 }, 2, ctx);
          assert.strictEqual(mdCalls, 0, "text chunks should be batched until rAF");
          rafQueue.shift()();
          assert.strictEqual(mdCalls, 1, "two text chunks should coalesce into one renderMarkdown call");
          assert.strictEqual(T.state.lastSeq, 2);

          T.handleAgentStreamFrame("agent", {
            compact: { reason: "auto", phase: "after", before: 5000, after: 1200 },
            run_id: "r1", seq: 3,
          }, 3, ctx);
          T.handleAgentStreamFrame("agent", {
            plan: { steps: [{ title: "step1", status: "completed" }] },
            run_id: "r1", seq: 4,
          }, 4, ctx);
          T.handleAgentStreamFrame("agent", {
            retry: { reason: "timeout", attempt: 1, limit: 3 },
            run_id: "r1", seq: 5,
          }, 5, ctx);
          T.handleAgentStreamFrame("agent", {
            usage: { input_tokens: 100 }, run_id: "r1", seq: 6,
          }, 6, ctx);
          T.handleAgentStreamFrame("agent", {
            usage: { input_tokens: 999 }, usage_purpose: "reply_review", run_id: "r1", seq: 7,
          }, 7, ctx);
          assert.strictEqual(T.state.contextUsage.input_tokens, 100, "reply_review usage must not overwrite anchor");

          // Steering user_message dedupe.
          T.handleAgentStreamFrame("agent", { user_message: "steer A", steering_id: "st1", run_id: "r1", seq: 8 }, 8, ctx);
          T.handleAgentStreamFrame("agent", { user_message: "steer A", steering_id: "st1", run_id: "r1", seq: 9 }, 9, ctx);
          const steerMsgs = getEl("transcript").children.filter((c) => c.textContent === "[插话] steer A");
          assert.strictEqual(steerMsgs.length, 1, "duplicate steering_id must dedupe");

          // Replays and reconnects must not duplicate text, reorder it or reveal private fields.
          const frame = (seq, data) => T.handleAgentStreamFrame("agent", {run_id: "r1", seq, ...data}, seq, ctx);
          frame(9, {text: "duplicate"});
          frame(10, {text: "foreign", run_id: "other"});
          assert.throws(() => frame(11, {text: "gap"}), /序号/);
          assert.strictEqual(T.state.lastSeq, 9);
          frame(12, {first_seq: 10, text: "abc", thinking: "private"});
          assert.strictEqual(ctx.assistantText, "Helloabc");
          assert.ok(!ctx.thinkingText);
          frame(13, {tool:{tool_id: "one", name: "read", phase: "start"}, seal_text:true});
          assert.strictEqual(ctx.assistantText, "");
          frame(14, {tool:{tool_id: "one", name: "read", phase: "end", result:{content: "output"}}});
          frame(15, {tool:{tool_id: "one", name: "read", phase: "start"}});
          ctx.flush();
          assert.strictEqual(ctx.activity.tools.size, 1);
          assert.strictEqual(ctx.activity.tools.get("one").status, "completed");
          assert.ok(!ctx.activity.details.open);
          assert.strictEqual(ctx.activity.rows.size, 0);
          ctx.activity.details.open = true;
          ctx.activity.details.ontoggle();
          assert.strictEqual(ctx.activity.rows.size, 1);
          const receipt = ctx.activity.rows.get("one");
          receipt.open = true;
          receipt.ontoggle();
          assert.ok(receipt.querySelector("pre").textContent.includes("output"));
          frame(16, {text:"answer"});
          ctx.flush();
          const resumed = T.createStreamContext("s1", T.state.abortCtrl = new AbortController());
          assert.strictEqual(resumed, ctx);
          frame(17, {text:"!"});
          assert.strictEqual(ctx.assistantText, "answer!");
          frame(18, {tool:{tool_id:"two", name:"run", phase:"start"}});
          T.handleAgentStreamFrame("done", {run_id:"r1",seq:19,cancelled:true}, 19, ctx);
          assert.strictEqual(ctx.activity.tools.get("two").status, "cancelled");
          frame(20, {text:"late"});
          assert.strictEqual(ctx.assistantText, "answer!");

          // 3. Steering with attachments blocked without clearing input or attachments.
          T.state.running = true;
          T.state.attachments = [{ name: "a.png", media_type: "image/png", dataUrl: "data:image/png;base64,AA" }];
          getEl("promptInput").value = "keep me";
          fetchCalls.length = 0;
          await T.sendPrompt();
          assert.strictEqual(getEl("promptInput").value, "keep me");
          assert.strictEqual(T.state.attachments.length, 1);
          assert.strictEqual(fetchCalls.length, 0);
          T.state.attachments = [];

          // 4. Synchronous isSending guard blocks double-click send.
          T.state.running = false;
          T.state.activeSessionId = "s2";
          let releaseMsg;
          const gate = new Promise((r) => { releaseMsg = r; });
          fetchHandler = async (url) => {
            if (url.includes("/messages")) {
              await gate;
              return { ok: true, status: 200, json: async () => ({}), body: makeSseBody(['id: 1\nevent: done\ndata: {"run_id":"r2","cancelled":false}\n\n']) };
            }
            return { ok: true, status: 200, json: async () => ({ sessions: [], entries: [] }) };
          };
          getEl("promptInput").value = "first";
          const pFirst = T.sendPrompt();
          const pSecond = T.sendPrompt();
          releaseMsg();
          await Promise.all([pFirst, pSecond]);
          const msgPosts = fetchCalls.filter((c) => c.url.includes("/messages"));
          assert.strictEqual(msgPosts.length, 1, "double click send must send only once");

          // 5. openSession race drops stale response + unpaired tool_use renders interrupted + no /cancel on switch.
          fetchCalls.length = 0;
          let resolveOld;
          fetchHandler = async (url) => {
            if (url.includes("/sessions/old?")) {
              await new Promise((r) => { resolveOld = r; });
              return { ok: true, status: 200, json: async () => ({ session: { title: "OLD" }, messages: [], running: false }) };
            }
            if (url.includes("/sessions/new?")) {
              return {
                ok: true, status: 200,
                json: async () => ({
                  session: { title: "NEW" },
                  running: false,
                  messages: [{
                    role: "assistant",
                    content: [{ type: "tool_use", id: "orphan_1", name: "run", arguments: { cmd: "sleep" } }],
                  }],
                }),
              };
            }
            return { ok: true, status: 200, json: async () => ({}) };
          };
          T.state.running = true;
          const oldOpen = T.openSession("old");
          await T.openSession("new");
          resolveOld();
          await oldOpen;
          assert.strictEqual(getEl("chatTitle").textContent, "NEW", "stale openSession must be ignored");
          assert.ok(!fetchCalls.some((c) => c.url.includes("/cancel")), "switching sessions must NOT call /cancel");
          const toolStatus = getEl("transcript").querySelector(".tool-status");
          assert.ok(toolStatus && toolStatus.textContent === "已中断", "unpaired tool_use must render interrupted when !running");

          // 6. openSession running=true restores approval card, attaches /events, handles unexpected EOF reconnect backoff, and resync_required reloads snapshot.
          fetchCalls.length = 0;
          let eventsAttempt = 0;
          fetchHandler = async (url) => {
            if (url.includes("/sessions/live?")) {
              return {
                ok: true, status: 200,
                json: async () => ({
                  session: { title: "LIVE" },
                  running: true,
                  active_run_id: "rlive",
                  last_seq: 5,
                  messages: [],
                  pending_permissions: [{ permission_id: "plive", tool: "run", detail: "echo hi", options: ["allow_once", "deny"] }],
                }),
              };
            }
            if (url.includes("/sessions/live/events")) {
              eventsAttempt += 1;
              if (eventsAttempt === 1) {
                return { ok: true, status: 200, body: makeSseBody([": ping\n\n"]) };
              }
              if (eventsAttempt === 2) {
                return {
                  ok: true, status: 200,
                  body: makeSseBody(['event: resync_required\ndata: {"reason":"cursor_evicted","run_id":"rlive"}\n\n']),
                };
              }
              return {
                ok: true, status: 200,
                body: makeSseBody(['id: 6\nevent: done\ndata: {"run_id":"rlive","cancelled":false}\n\n']),
              };
            }
            return { ok: true, status: 200, json: async () => ({ sessions: [], entries: [] }) };
          };
          timers.length = 0;
          await T.openSession("live");
          await flushMicro();
          assert.strictEqual(doc.querySelectorAll(".perm-card").length, 1, "pending permission card must restore");
          assert.strictEqual(eventsAttempt, 1);
          assert.ok(timers.some((t) => !t.cleared && t.ms === 500), "unexpected EOF must schedule 500ms reconnect");
          const reconnectTimer = timers.find((t) => !t.cleared && t.ms === 500);
          reconnectTimer.fn();
          await flushMicro();
          await flushMicro();
          await flushMicro();
          assert.ok(eventsAttempt >= 2, "reconnect must call /events again");
          const liveGets = fetchCalls.filter((c) => c.url.includes("/sessions/live?")).length;
          assert.ok(liveGets >= 2, "cursor_evicted must reload session snapshot");

          // Verify infinite cursor_evicted loop is bounded by resyncReloadCount <= 3.
          fetchCalls.length = 0;
          let stormCount = 0;
          fetchHandler = async (url) => {
            if (url.includes("/sessions/storm?")) {
              return {
                ok: true, status: 200,
                json: async () => ({
                  session: { title: "STORM" },
                  running: true,
                  active_run_id: "rstorm",
                  last_seq: 1,
                  messages: [],
                }),
              };
            }
            if (url.includes("/sessions/storm/events")) {
              stormCount += 1;
              return {
                ok: true, status: 200,
                body: makeSseBody(['event: resync_required\ndata: {"reason":"cursor_evicted","run_id":"rstorm"}\n\n']),
              };
            }
            return { ok: true, status: 200, json: async () => ({ sessions: [], entries: [] }) };
          };
          await T.openSession("storm");
          for (let i = 0; i < 10; i++) await flushMicro();
          assert.ok(stormCount <= 4, `resync storm must be bounded, got ${stormCount}`);
          assert.strictEqual(T.state.running, false);

          // 7. stopTurn calls /cancel and expires pending permission cards.
          T.appendPermissionCard({ permission_id: "p_stop", tool: "run", detail: "wait", options: ["allow_once", "deny"] });
          fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) });
          await T.stopTurn();
          assert.ok(doc.querySelector(".perm-card .perm-actions").innerHTML.includes("已取消"));

          // 8. streamTerminal renders truncated event and ignores stale terminal stream.
          T.state.terminalId = "t1";
          getEl("termOutput").textContent = "";
          fetchHandler = async () => ({
            ok: true, status: 200,
            body: makeSseBody([
              ': ping\n\n',
              'event: output\ndata: {"plain":"hi"}\n\n',
              'event: truncated\ndata: {"dropped_chunks":7,"message":"已略过 7 条中间帧"}\n\n',
            ]),
          });
          await T.streamTerminal("t1");
          assert.ok(getEl("termOutput").textContent.includes("hi"));
          assert.ok(getEl("termOutput").textContent.includes("已略过 7 条中间帧"));

          // Stale terminal stream must not pollute active terminal output.
          T.state.terminalId = "t2";
          getEl("termOutput").textContent = "";
          fetchHandler = async () => ({
            ok: true, status: 200,
            body: makeSseBody(['event: output\ndata: {"plain":"STALE"}\n\n']),
          });
          await T.streamTerminal("t1");
          assert.strictEqual(getEl("termOutput").textContent, "");

          console.log("ALL_PHASE4_WEB_CHECKS_OK");
        })().catch((err) => {
          console.error(err);
          process.exit(1);
        });
        """
    )
    proc = subprocess.run([node, "-e", harness, str(APP_JS)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "ALL_PHASE4_WEB_CHECKS_OK" in proc.stdout
