"""Exercise the real desktop_web renderer with a fixed synthetic event workload.

Run with the project's Python and Playwright Chromium. No model, daemon,
project permissions or external URLs are used. Pass --js to compare a saved
renderer against the same HTML, styles and browser.
"""
import argparse
import json
from pathlib import Path
import time

from playwright.sync_api import sync_playwright


WEB = Path(__file__).resolve().parents[1] / "src" / "codepulse" / "desktop_web"
MEASURE = """
window.runBenchmark = async () => {
  clearTranscript();
  state.activeSessionId = "probe";
  state.lastSeq = 0;
  state.activeRunId = "";
  const ctx = createStreamContext("probe", state.abortCtrl = new AbortController());
  const transcript = document.getElementById("transcript");
  let seq = 0, handler = 0, mutations = 0;
  const observer = new MutationObserver(() => mutations++);
  observer.observe(transcript, {subtree:true, childList:true, characterData:true});
  const send = data => {
    const t = performance.now();
    handleAgentStreamFrame("agent", {run_id:"probe", seq:++seq, ...data}, seq, ctx);
    handler += performance.now() - t;
  };
  const start = performance.now(), batches = [];
  let last = start;
  for (let i = 0; i < 50; i++) {
    for (let j = 0; j < 200; j++) send({text:"测"});
    for (let j = 0; j < 10; j++) {
      const tool_id = String(i * 10 + j);
      for (const phase of ["requested", "start", "end"]) {
        send({tool:{tool_id, name:"read", phase, arguments:{path:"main.py"},
                    result:phase === "end" ? {content:"ok"} : null}});
      }
    }
    await new Promise(r => requestAnimationFrame(r));
    const now = performance.now();
    batches.push(now - last);
    last = now;
  }
  ctx.flush();
  observer.disconnect();
  const text = Array.from(document.querySelectorAll(".msg-assistant"), el => el.textContent).join("");
  if (text !== "测".repeat(10000)) throw Error("Answer differs from input");
  const tools = ctx.activity?.tools;
  if (tools && (tools.size !== 500 || [...tools.values()].some(t => t.status !== "completed")))
    throw Error("Missing tool receipts");
  return {mutations, ms:last-start, first10:batches.slice(0,10).reduce((a,b)=>a+b),
    last10:batches.slice(-10).reduce((a,b)=>a+b), worst:Math.max(...batches),
    chars:text.length, top:transcript.children.length, frames:seq, handler};
};
"""


def measure(browser, script):
    page = browser.new_page(viewport={"width": 1440, "height": 880})
    source, sep, _ = script.read_text(encoding="utf-8").rpartition("loadBootstrap();")
    if not sep:
        raise ValueError("Missing bootstrap entry point")

    def serve(route):
        path = route.request.url
        if path == "http://localhost/":
            route.fulfill(path=WEB / "index.html", content_type="text/html; charset=utf-8")
        elif path == "http://localhost/styles.css":
            route.fulfill(path=WEB / "styles.css", content_type="text/css")
        elif path == "http://localhost/app.js":
            route.fulfill(body=source + MEASURE, content_type="text/javascript; charset=utf-8")
        else:
            route.abort()

    page.route("**/*", serve)
    page.goto("http://localhost/")
    page.evaluate("document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(r)))")
    cdp = page.context.new_cdp_session(page)
    cdp.send("Performance.enable")
    system = browser.new_browser_cdp_session()

    def cpu():
        return {p["id"]: p["cpuTime"] for p in system.send("SystemInfo.getProcessInfo")["processInfo"]}

    def metrics():
        keys = {"LayoutCount", "RecalcStyleCount", "JSHeapUsedSize", "TaskDuration", "Nodes"}
        return {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]
                if m["name"] in keys}

    before = metrics()
    initial = cpu()
    start = time.perf_counter()
    result = page.evaluate("runBenchmark()")
    final = cpu()
    elapsed = time.perf_counter() - start
    result.update({key: value - before[key] for key, value in metrics().items()})
    result["browser"] = browser.version
    result["cpu_window_s"] = elapsed
    result["cpu_seconds"] = sum(final[k] - initial[k] for k in final.keys() & initial.keys())
    result["cpu_one_core_pct"] = result["cpu_seconds"] / elapsed * 100
    result["process_set_changed"] = initial.keys() != final.keys()
    # Measure the first expansion separately from the collapsed workload.
    if page.locator(".turn-details > summary").count():
        result["open_ms"] = page.evaluate("""async () => {
          const t = performance.now();
          document.querySelector(".turn-details > summary").click();
          await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
          return performance.now() - t;
        }""")
        assert page.locator(".turn-details > .tool-card").count() == 500
    page.close()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--js", type=Path, default=WEB / "app.js")
    with sync_playwright() as playwright:
        print(json.dumps(measure(playwright.chromium.launch(), parser.parse_args().js), indent=2))
