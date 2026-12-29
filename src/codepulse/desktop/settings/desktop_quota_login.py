"""Built-in isolated QtWebEngine login dialog with passive balance/voucher auto-capture.

Users sign in directly on the provider's official web console inside this
dialog (no manual F12 Cookie copying or JSON path guessing).

How auto-capture works:
- A lightweight read-only observer script mirrors JSON responses from
  ``window.fetch`` and ``XMLHttpRequest`` (strictly skipping auth/login/captcha
  URLs and never touching request bodies or passwords).
- Python inspects captured JSON payloads with
  ``extract_balance_candidates_from_json`` to automatically discover exact
  balance, voucher (代金券), coupon, and cash endpoints + JSON paths + safe
  routing headers (such as ``x-subject-id``).
- Discovered read-only ``GET`` recipes and domain Cookies are encrypted at rest
  with ``AccountKeyring`` (DPAPI + AES-256-GCM) so future refreshes update
  automatically without reopening the browser.
- Uses an explicit high-contrast inline confirmation bar instead of native
  ``QInputDialog`` / ``QMessageBox`` so app theme stylesheets never cause
  unreadable black-on-black popups.
"""
from __future__ import annotations

from collections.abc import Callable
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

from PySide6.QtCore import QRect, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from codepulse import quota_feature, userdirs
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_menu import MENU_SHADOW_RING, RoundedMenu
from codepulse.desktop.theme.desktop_popup import paint_popup_shadow
from codepulse.desktop.settings.quota_picker import QuotaPicker, candidate_description, quota_button
from codepulse.provider_quota import _match_scnet_grant, invalidate_quota_cache
from codepulse.provider_quota_cookie import (
    scnet_page_snapshot,
    update_scnet_page_snapshot,
    ConsoleProfile,
    _parse_amount,
    _valid_quantity,
    clear_provider_browser_profile,
    clear_provider_cookies,
    domain_matches,
    extract_balance_candidates_from_json,
    extract_routing_headers,
    format_cookie_header,
    format_quota_value,
    format_recipe_provenance,
    parse_scnet_free_quota,
    recipe_from_candidate,
    safe_profile_dirname,
    sanitize_captures_for_schema,
    save_provider_cookies,
)

_LOG = logging.getLogger(__name__)

_SCNET_CHECK_SECONDS = 210
_SCNET_RECHECK_MS = 12000
_SCNET_NORMAL_MS = 60000
_SCNET_RETRY_MS = (15000, 30000, 60000, 120000, 240000, 300000)


def _scnet_needs_login(url: QUrl) -> bool:
    # An offline browser error or an empty document is not evidence of expiry.
    if url.scheme() != "https":
        return False
    if url.host() != "www.scnet.cn":
        return True  # Stop at external verification. Never drive the redirected page.
    return bool(re.search(r"(?:^|/)(?:login|signin|sign-in|sso)(?:/|[?.]|$)",
                          url.path() + "/" + url.fragment(), re.I))

def _console_url_allowed(url: str, domains: tuple[str, ...]) -> bool:
    if not url or "\\" in url or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.username is None and parts.port in (None, 443)
                and domain_matches(parts.hostname or "", domains))
    except ValueError:
        return False


_OBSERVER_JS = r"""
(() => {
  const domains = __CP_CONSOLE_DOMAINS__;
  function allowed(url) {
    try {
      const u = new URL(url, location.href);
      return u.protocol === 'https:' && !u.port && !u.username && !u.password &&
        domains.some(domain => u.hostname === domain || u.hostname.endsWith('.' + domain));
    } catch (_) { return false; }
  }
  if (!allowed(location.href)) return;
  if (window.__cpQuotaObserverInstalled) return;
  window.__cpQuotaObserverInstalled = true;
  const MAX_ITEMS = 80;
  const MAX_BODY = 524288;
  const SKIP_RE = /(?:login|signin|sign-in|logout|password|passwd|captcha|oauth|authorize|register|signup|csrf|telemetry|analytics|beacon|sentry)/i;
  const ALLOW_HDRS = new Set(['x-subject-id','bigmodel-organization','bigmodel-project','x-tenant-id','x-org-id','x-workspace-id']);
  const store = (window.__cpQuotaCaptures = []);

  function pickHeaders(hdrs) {
    const out = {};
    if (!hdrs) return out;
    try {
      const add = (k, v) => {
        const lk = String(k || '').toLowerCase();
        if (!v) return;
        if (ALLOW_HDRS.has(lk)) {
          out[lk] = String(v).slice(0, 4096);
        }
      };
      if (typeof hdrs.forEach === 'function') {
        hdrs.forEach((v, k) => add(k, v));
      } else if (Array.isArray(hdrs)) {
        hdrs.forEach(pair => { if (Array.isArray(pair) && pair.length >= 2) add(pair[0], pair[1]); });
      } else if (typeof hdrs === 'object') {
        Object.keys(hdrs).forEach(k => add(k, hdrs[k]));
      }
    } catch (_) {}
    return out;
  }

  function pushRecord(url, method, status, bodyText, reqHeaders) {
    try {
      const fullUrl = new URL(String(url || ''), location.href).href;
      if (!allowed(fullUrl) || SKIP_RE.test(fullUrl)) return;
      if (!bodyText || bodyText.length > MAX_BODY) return;
      const trimmed = bodyText.trim();
      if (!(trimmed.startsWith('{') || trimmed.startsWith('['))) return;
      if (store.length >= MAX_ITEMS) store.shift();
      const rec = {
        url: fullUrl,
        method: String(method || 'GET').toUpperCase(),
        status: Number(status || 200),
        headers: reqHeaders || {},
        body: trimmed,
      };
      store.push(rec);
    } catch (_) {}
  }

  if (typeof window.fetch === 'function') {
    const origFetch = window.fetch;
    window.fetch = function(input, init) {
      let reqUrl = '';
      let method = 'GET';
      let reqHeaders = {};
      try {
        if (typeof input === 'string') reqUrl = input;
        else if (input && typeof input.url === 'string') {
          reqUrl = input.url;
          method = input.method || method;
          reqHeaders = pickHeaders(input.headers);
        }
        if (init) {
          if (init.method) method = init.method;
          if (init.headers) reqHeaders = Object.assign(reqHeaders, pickHeaders(init.headers));
        }
      } catch (_) {}
      return origFetch.apply(this, arguments).then(resp => {
        try {
          if (resp && resp.status === 200 && allowed(resp.url || reqUrl) && !SKIP_RE.test(reqUrl)) {
            const ct = (resp.headers && resp.headers.get && resp.headers.get('content-type')) || '';
            if (!ct || /json|javascript|text\/plain/i.test(ct)) {
              resp.clone().text().then(txt => pushRecord(resp.url || reqUrl, method, resp.status, txt, reqHeaders)).catch(() => {});
            }
          }
        } catch (_) {}
        return resp;
      });
    };
  }

  const origOpen = XMLHttpRequest.prototype.open;
  const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {
    this.__cpMethod = String(method || 'GET').toUpperCase();
    this.__cpUrl = String(url || '');
    this.__cpHeaders = {};
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function(name, value) {
    try {
      const lk = String(name || '').toLowerCase();
      if (value && ALLOW_HDRS.has(lk)) {
        if (!this.__cpHeaders) this.__cpHeaders = {};
        this.__cpHeaders[lk] = String(value).slice(0, 4096);
      }
    } catch (_) {}
    return origSetHeader.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function() {
    this.addEventListener('load', () => {
      try {
        if (this.status === 200 && allowed(this.responseURL || this.__cpUrl)) {
          let txt = '';
          if (!this.responseType || this.responseType === 'text') {
            txt = this.responseText;
          } else if (this.responseType === 'json' && this.response != null) {
            txt = JSON.stringify(this.response);
          }
          if (txt) {
            pushRecord(this.responseURL || this.__cpUrl, this.__cpMethod, this.status, txt, this.__cpHeaders);
          }
        }
      } catch (_) {}
    });
    return origSend.apply(this, arguments);
  };
})();
"""

_DRAIN_CAPTURES_JS = r"""
(() => {
  if (!Array.isArray(window.__cpQuotaCaptures) || !window.__cpQuotaCaptures.length) return '[]';
  return JSON.stringify(window.__cpQuotaCaptures.splice(0, 80));
})()
"""

_SCNET_PLAN_JS = r"""
(() => {
  const pages = [document, ...Array.from(document.querySelectorAll("iframe"))
    .filter(f => f.getClientRects().length).map(f => f.contentDocument).filter(Boolean)];
  if (pages.some(p => /登录已过期|登录状态已失效|请重新登录/.test(p.body?.innerText || ""))) return "login";
  for (const p of pages) {
    const body = (p.body?.innerText || "").split("消耗统计")[0];
    if (!body.includes("生效中")) continue;
    // The rolling counters contain 0..9 for each digit. Only their numeric
    // accessible labels describe the displayed amount.
    const heading = /套餐\s*Credits\s*用量/i;
    if (!heading.test(body)) continue;
    const title = Array.from(p.querySelectorAll("div,span,p,h3,h4"))
      .find(el => heading.test(el.innerText) && el.innerText.trim().length < 24 && el.getClientRects().length);
    for (let box = title?.parentElement; box; box = box.parentElement) {
      if (!box.innerText.includes("已用") || !box.innerText.includes("剩余")) continue;
      // Only the total and balance have accessible amounts. The chart has
      // unrelated percentage labels, and its legend repeats animated digits.
      const amounts = Array.from(box.querySelectorAll("[aria-label],[aria-valuenow],[title]"), el =>
        (el.getAttribute("aria-label") || el.getAttribute("aria-valuenow") || el.title || "").trim()
      ).filter(value => /^[\d,]+\.\d{2}$/.test(value));
      if (amounts.length === 2) return "summary " + amounts.join(" ");
      if (amounts.length) return "";
      const usage = box.innerText.split(heading)[1]?.split("消耗统计")[0] || "";
      if (/0\s+1\s+2\s+3\s+4\s+5\s+6\s+7\s+8\s+9/.test(usage)) return "";
      return (usage.match(/[\d,]+(?:\.\d+)?\s*Credits/gi) || []).join(" ");
    }
  }
  return "";
})()
"""


def _scnet_plan_snapshot(raw: Any) -> dict[str, Any] | None:
    raw = str(raw or "")
    summary = raw.startswith("summary ")
    numbers = raw.split()[1:] if summary else re.findall(r"([\d,]+(?:\.\d+)?)\s*Credits", raw, re.I)
    if not all(re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", n) for n in numbers):
        return None
    if len(numbers) not in ((2,) if summary else (3, 4)):
        return None
    total, balance, *legend = [float(n.replace(",", "")) for n in numbers]
    used = round(total - balance, 2)
    if total <= 0 or balance > total or (legend and legend not in ([used], [balance, used])):
        return None
    return dict(selection="scnet_plan", unit="credits", amount=balance, total=total, used=used,
                headline=f"{balance:,.2f} Credits", detail="Token Plan",
                capturedAt=time.time(), syncPlan=True)


_SCNET_TABLE_JS = r"""
(() => {
  const pages = [document];
  for (const frame of document.querySelectorAll("iframe")) {
    if (frame.contentDocument && frame.getClientRects().length) pages.push(frame.contentDocument);
  }
  if (pages.some(p => /登录已过期|登录状态已失效|请重新登录/.test(p.body?.innerText || ""))) return "login";
  for (const page of pages) {
    const text = page.body?.innerText || "";
    const title = "有可用额度条数";
    if (!text.includes(title) || !text.includes("额度余量")) continue;
    // Animated counters expose every digit in innerText. Read the accessible value instead.
    let count = text.match(/有可用额度条数\s*(\d{1,5})\s*条/)?.[1];
    const label = Array.from(page.querySelectorAll("span,div,p,h3,h4"))
      .find(el => el.textContent.trim() === title && el.getClientRects().length);
    for (let card = label?.parentElement; card; card = card.parentElement) {
      if (card.innerText.includes("使用率超") || card.innerText.includes("额度余量")) break;
      const counter = Array.from(card.querySelectorAll("[aria-label],[aria-valuenow],[title]"))
        .find(el => /^\d{1,5}$/.test(el.getAttribute("aria-label") || el.getAttribute("aria-valuenow") || el.title));
      if (counter) {
        count = counter.getAttribute("aria-label") || counter.getAttribute("aria-valuenow") || counter.title;
        break;
      }
    }
    if (!count) return "";
    const rows = [];
    for (const tr of page.querySelectorAll("tr,[role=row]")) {
      if (!tr.getClientRects().length) continue;
      const cells = Array.from(tr.querySelectorAll("td,[role=cell],[role=gridcell]"), el => el.innerText.trim());
      if (cells.length < 4 || !cells.some(v => v === "生效中")) continue;
      const pair = cells[2].match(/剩\s*([\d,]+)\s*\/\s*共\s*([\d,]+)/);
      if (!pair) continue;
      const model = cells[1].replace(/复制.*$/, "").trim().split(/\s/)[0];
      const dates = cells.slice(3).join(" ").match(/\d{4}-\d{2}-\d{2}/g) || [];
      rows.push([cells[0], model, "剩", pair[1], "/", "共", pair[2], ...dates, "生效中"].join(" "));
    }
    const header = title + " " + count + " 条 可用模型 额度余量 ";
    if (rows.length) return header + rows.join("\n");
    return header + text.split("额度余量").slice(1).join(" ").slice(0, 100000);
  }
  return "";
})()
"""


def _scnet_table_snapshot(raw: Any) -> dict[str, Any] | None:
    """Read the displayed remaining counts, never the rounded percentages."""
    text = " ".join(str(raw or "").split())
    count = re.search(r"有可用额度条数\s*(\d{1,5})\s*条", text)
    if not count or not int(count[1]) or "可用模型" not in text:
        return None
    table = text.partition("额度余量")[2]
    rows = re.finditer(
        r"(?<!\S)(\d{1,5})\s+([A-Za-z0-9_./:+-]{1,128})\s+"
        r"(?:剩余\s*[\d.]+\s*%\s*)?剩\s*([\d,]{1,20})\s*/\s*共\s*([\d,]{1,20})"
        r"(?=\s)(.{0,120}?)生效中", table,
    )
    models: dict[str, int] = {}
    records = []
    seen: set[int] = set()
    for row in rows:
        index, name, left, total, dates = row.groups()
        if int(index) in seen or "共" in dates or "过期" in dates or "用尽" in dates:
            return None
        if not all(re.fullmatch(r"\d+|\d{1,3}(?:,\d{3})+", n) for n in (left, total)):
            return None
        amount = int(left.replace(",", ""))
        if not 0 < amount <= int(total.replace(",", "")):
            return None
        seen.add(int(index))
        days = re.findall(r"\d{4}-\d{2}-\d{2}", dates)
        records.append({"model": name, "remaining": amount, "total": int(total.replace(",", "")),
                        "expiry": days[-1] if days else "", "received": days[0] if len(days) > 1 else ""})
        models[name] = models.get(name, 0) + amount
    if len(seen) != int(count[1]):
        return None
    balance = sum(models.values())
    return {
        "selection": "scnet_page", "byModel": models, "quotaRecords": records, "unit": "tokens", "currency": "",
        "amount": balance, "headline": format_quota_value(balance, "", "tokens"),
        "detail": " · ".join(f"{name} {value:,} tok" for name, value in models.items()),
        "capturedAt": time.time(),
    }


_BALANCE_EXTRACT_JS = r"""
(() => {
  const texts = [];
  if (document.body && document.body.innerText) texts.push(document.body.innerText);
  document.querySelectorAll('iframe').forEach(f => {
    try {
      if (f.contentDocument && f.contentDocument.body && f.contentDocument.body.innerText) {
        texts.push(f.contentDocument.body.innerText);
      }
    } catch (_) {}
  });
  const text = texts.join('\n---\n');
  if (!text) return JSON.stringify({ candidates: [] });
  const lines = text.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  const kwRe = /(可用余额|账户余额|现金余额|总余额|代金券|优惠券|抵扣券|券余额|赠送金额|赠送金|剩余额度|剩余余额|当前余额|可用额度|账户可用|免费额度|剩余积分|可用积分|当前积分|积分余额|积分|剩余点数|可用点数|点数|算力|剩余次数|可用次数|剩余\s*token|可用\s*token|资源包|余量|余额|remaining\s+(?:balance|credits?|tokens?|points?)|remaining|balance|credits?|points?|tokens?|voucher|coupon)/i;
  const skipLineRe = /(编号|订单号|流水号|优惠券编号|券号|ID)/i;
  const out = [];
  const seen = new Set();
  for (let i = 0; i < lines.length && out.length < 64; i++) {
    const line = lines[i];
    const match = line.match(kwRe);
    if (!match || skipLineRe.test(line) || /已过期|已失效|已作废|已用完|expired|inactive/i.test(line)) continue;
    const label = match[0];
    // A label may be followed by its value on the next line. Never search past another field.
    const tail = line.slice(match.index + label.length).replace(/^[\s:：=]+/, '');
    if (!tail && /\d/.test(line.slice(0, match.index))) continue;
    const raw = tail || lines[i + 1] || '';
    if (!raw || raw.length > 72 || !/\d/.test(raw)) continue;
    const key = label + '|' + raw;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({label, raw});
  }
  return JSON.stringify({ candidates: out });
})()
"""


def parse_manual_balance(raw_text: str) -> dict[str, Any] | None:
    """Parse currency (``¥12.34`` / ``-$5.60``) or quantity units (``5000 积分`` / ``1.2M tok`` / ``120 次`` / ``78%``)."""
    s = str(raw_text or "").strip()
    if not s or len(s) > 72 or ("," in s and not re.search(r"(?<![\d,])\d{1,3}(?:,\d{3})+(?![\d,])", s)):
        return None
    # Non-currency units first so "5000 积分" / "1.2M tok" / "78%" never fall into bare-number currency handling
    qm = re.fullmatch(
        r"(-?)\s*([0-9][0-9,]*(?:\.[0-9]{1,6})?)\s*(万|亿|[KMB])?\s*(积分|points?|pts|点数|点|credits?|tokens?|tok|次|calls?|额度|%)",
        s,
        re.I,
    )
    if qm:
        neg = qm.group(1) == "-"
        num = float(qm.group(2).replace(",", ""))
        scale = (qm.group(3) or "").upper()
        if scale == "K":
            num *= 1e3
        elif scale == "M":
            num *= 1e6
        elif scale == "B":
            num *= 1e9
        elif scale == "万":
            num *= 1e4
        elif scale == "亿":
            num *= 1e8
        if neg:
            num = -num
        u_raw = qm.group(4).lower()
        if u_raw == "%":
            if not 0 <= num <= 100:
                return None
            unit = "percent"
        elif u_raw in {"token", "tokens", "tok"}:
            unit = "tokens"
        elif u_raw in {"积分", "point", "points", "pts"}:
            unit = "points"
        elif u_raw in {"点", "点数", "credit", "credits"}:
            unit = "credits"
        elif u_raw in {"次", "call", "calls"}:
            unit = "calls"
        else:
            unit = "quota"
        if not _valid_quantity(num, unit):
            return None
        return {
            "headline": format_quota_value(num, "", unit),
            "amount": num,
            "currency": "",
            "unit": unit,
            "capturedAt": time.time(),
        }

    if re.search(r"[0-9][eE][+-]?[0-9]|\.[0-9]{11}", s):
        return None
    num, currency = _parse_amount(s)
    if num is None:
        return None
    unit = "currency" if currency else ""
    headline = format_quota_value(num, currency, unit) if currency else f"{num:g}"
    return {"headline": headline, "amount": num, "currency": currency, "unit": unit, "capturedAt": time.time()}


def should_bind_candidate(
    cand: dict[str, Any] | None,
    raw_text: str,
    *,
    manual_override: bool,
) -> bool:
    """Return True when saving should bind to ``cand`` (immune to display rounding).

    Only breaks the binding when the user actually edited the text box to a
    different value than the candidate's pre-filled headline.
    """
    if not cand:
        return False
    text = str(raw_text or "").strip()
    cand_headline = str(cand.get("headline") or "").strip()
    if not manual_override:
        return True
    if text and text == cand_headline:
        return True
    snap = parse_manual_balance(text)
    if snap is None:
        return False
    return (
        str(cand.get("currency") or "") == snap.get("currency")
        and str(cand.get("unit") or "") == snap.get("unit")
        and abs(float(cand.get("amount") or 0) - float(snap.get("amount") or 0)) < 1e-6
    )


def format_candidate_row(cand: dict[str, Any]) -> str:
    """Format one candidate into a clear, auditable single-line summary for the picker."""
    source_kind = str(cand.get("sourceKind") or "dom")
    mode = str(cand.get("mode") or "path")
    replayable = bool(cand.get("replayable"))
    if source_kind != "api":
        tag = "[页面]"
    elif mode == "sum":
        tag = "[合计·谨慎]"
    elif not replayable:
        tag = "[快照·POST]"
    elif mode == "diff":
        tag = "[自动·总量减已用]"
    elif mode == "match":
        tag = "[自动·锁单条]"
    else:
        tag = "[自动·固定字段]"

    label = str(cand.get("label") or "余额")
    headline = str(cand.get("headline") or "")
    parts = [f"{tag}  {headline}  {label}"]

    meta = cand.get("meta") if isinstance(cand.get("meta"), dict) else {}
    if meta.get("faceValue"):
        c_unit = str(cand.get("unit") or ("currency" if cand.get("currency") else "quota"))
        c_cur = str(cand.get("currency") or "")
        lbl_fv = "总量" if c_unit != "currency" else "面值"
        parts.append(f"{lbl_fv} {format_quota_value(float(meta['faceValue']), c_cur, c_unit)}")
    if meta.get("statusText"):
        parts.append(f"状态:{meta['statusText']}")
    if meta.get("expireTime"):
        parts.append(f"到期:{meta['expireTime']}")
    if meta.get("scope"):
        parts.append(f"范围:{meta['scope']}")
    if meta.get("idValue"):
        id_val = str(meta["idValue"])
        tail = id_val[-6:] if len(id_val) > 6 else id_val
        parts.append(f"编号:…{tail}")
    if source_kind == "api":
        jp = str(cand.get("jsonPath") or "")
        short_jp = ("…" + jp[-28:]) if len(jp) > 29 else jp
        if short_jp:
            parts.append(short_jp)
    return "  ·  ".join(parts)


def describe_candidate_binding(cand: dict[str, Any] | None) -> str:
    """Explain literally what saving ``cand`` will lock for future refreshes."""
    if not cand:
        return "仅保存静态快照"
    if cand.get("sourceKind") != "api":
        return "仅保存静态快照"
    mode = str(cand.get("mode") or "path")
    if not cand.get("replayable"):
        return "无法自动刷新，仅保存快照"
    recipe = recipe_from_candidate(cand, pinned=True)
    prov = format_recipe_provenance(recipe) if recipe else str(cand.get("jsonPath") or "")
    if mode == "match":
        return f"按编号锁定 · {prov}" if prov else "按编号锁定"
    if mode == "diff":
        base = f"差值计算（{cand.get('totalPath')} - {cand.get('usedPath')}）"
        return f"{base} · {prov}" if prov else base
    if mode == "sum":
        return f"人工合计 · {prov}" if prov else "人工合计"
    return f"锁定字段 · {prov}" if prov else "锁定字段"


class _QuotaMenu(RoundedMenu):
    """Fixed-dark rounded menu matching QuotaLoginDialog's dark top bar without square Windows corners."""

    corner_radius = 10

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(
                MENU_SHADOW_RING, MENU_SHADOW_RING, -MENU_SHADOW_RING, -MENU_SHADOW_RING
            )
            paint_popup_shadow(painter, surface, self.corner_radius, ring=MENU_SHADOW_RING)
            theme.paint_surface(
                painter,
                surface,
                self.corner_radius,
                fill=QColor("#191d25"),
                border=QColor("#343c4b"),
            )
        QMenu.paintEvent(self, event)


class QuotaLoginDialog(QDialog):
    """Isolated WebEngine dialog that passively discovers balance/voucher APIs while signing in."""

    completed = Signal(str)
    _STATUS_STYLE_DEFAULT = "color:#a4b1c6;font-size:12px;font-weight:400;"
    _STATUS_STYLE_WARN = "color:#fbbf24;font-size:12px;font-weight:400;"
    _STATUS_STYLE_OK = "color:#4ade80;font-size:12px;font-weight:500;"

    def __init__(
        self,
        parent: QWidget | None,
        *,
        provider_id: str,
        provider_name: str,
        profile_cfg: ConsoleProfile,
        model: str = "",
    ) -> None:
        super().__init__(parent)
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineSettings
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self._provider_id = provider_id
        self._provider_name = provider_name
        self._profile_cfg = profile_cfg
        self._is_auto_cookie = bool(profile_cfg.adapter)
        self._captured_cookies: dict[str, str] = {}
        self._captured_cookie_entries: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._extra: dict[str, Any] = {}
        self._api_candidates: dict[tuple[str, str], dict[str, Any]] = {}  # (url, jsonPath) -> candidate
        self._results_evicted = False
        self._raw_captures: dict[tuple[str, str], dict[str, Any]] = {}  # (method, url_no_query) -> record
        self._saved_snapshot: dict[str, Any] | None = None
        self._closing = False
        self._sync_url = ""
        self._restoring = False
        self._sync_pause = ""
        self._sync_failures = 0
        self._sync_loading = False
        self._check_until = 0.0
        self._next_call_reload = 0.0
        self._plan_sync = profile_cfg.adapter == "scnet_cookie" and bool(
            scnet_page_snapshot(provider_id).get("syncPlan"))
        self._sync_wait = 0
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.timeout.connect(self._reload_scnet)
        self._clear_profile_on_close = False

        self._selected: dict[str, Any] | None = None
        self._reading = False
        self._page_epoch = 0
        self._read_timer = QTimer(self)
        self._read_timer.setSingleShot(True)
        self._read_timer.timeout.connect(self._read_failed)
        self._auto_opened = False
        self._clear_pending = False
        self.setWindowTitle(f"控制台额度 · {provider_name}")
        screen = self.screen()
        area = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 860)
        self.resize(min(ui_px(1220), area.width() - ui_px(48)), min(ui_px(810), area.height() - ui_px(72)))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        # 固定深色控制台弹窗：light=True 防止深色主题反转器篡改字面色值。
        theme.style_widget(self, "QDialog { background:#0b0e14; }", light=True)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QWidget(self)
        bar.setObjectName("quotaLoginBar")
        theme.style_widget(bar, "#quotaLoginBar {background:#10131b;border-bottom:1px solid #292f3a;}", light=True)
        bar_layout = QHBoxLayout(bar)
        bar_layout.setContentsMargins(ui_px(16), ui_px(12), ui_px(16), ui_px(12))
        bar_layout.setSpacing(ui_px(8))
        info = QVBoxLayout()
        info.setSpacing(ui_px(3))
        title = QLabel()
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setText(provider_name[:24] + ("…" if len(provider_name) > 24 else ""))
        title.setToolTip(f"{provider_name} · {profile_cfg.label}")
        theme.style_widget(title, "font-weight:700;font-size:14px;color:#f0f4fd;", light=True)
        title.setMinimumWidth(ui_px(60))
        info.addWidget(title)
        self._status_lbl = QLabel("登录后，打开账户余额、密钥或套餐页面。")
        self._status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self._status_lbl.setWordWrap(True)
        theme.style_widget(self._status_lbl, self._STATUS_STYLE_DEFAULT, light=True)
        info.addWidget(self._status_lbl)
        bar_layout.addLayout(info, 1)
        home = quota_button("额度页")
        home.setToolTip("返回额度页")
        home.clicked.connect(lambda: self._web_view.load(QUrl(profile_cfg.login_url)))
        bar_layout.addWidget(home)
        if any("aliyun" in d for d in profile_cfg.cookie_domains):
            btn_voucher = quota_button("代金券")
            btn_voucher.clicked.connect(
                lambda: self._web_view.load(QUrl("https://usercenter2.aliyun.com/coupons/coupons"))
            )
            bar_layout.addWidget(btn_voucher)
        more = quota_button("更多", role="tab")
        menu_pad = MENU_SHADOW_RING + ui_px(5)
        self._menu = _QuotaMenu(more)
        theme.style_widget(
            self._menu,
            f"QMenu{{background:transparent;color:#e5eaf3;border:none;padding:{menu_pad}px;}}"
            f"QMenu::item{{font-size:13px;padding:{ui_px(8)}px {ui_px(20)}px;border-radius:{ui_px(6)}px;}}"
            "QMenu::item:selected{background:#2c3c57;color:white;}"
            f"QMenu::separator{{height:1px;background:#343946;margin:{ui_px(4)}px {ui_px(8)}px;}}",
            light=True,
        )
        self._manual_action = self._menu.addAction("手动录入额度", self._open_manual)
        self._menu.addAction("复制诊断结构", self._on_export_schema_clicked)
        self._menu.addSeparator()
        self._clear_button = self._menu.addAction("清除登录", self._confirm_clear)
        more.clicked.connect(lambda: self._menu.popup(more.mapToGlobal(more.rect().bottomLeft())))
        bar_layout.addWidget(more)
        self._clear_timer = QTimer(self)
        self._clear_timer.setSingleShot(True)
        self._clear_timer.timeout.connect(self._reset_clear)
        self._choose = quota_button("选择额度")
        _choose_sp = self._choose.sizePolicy()
        _choose_sp.setRetainSizeWhenHidden(True)
        self._choose.setSizePolicy(_choose_sp)
        self._choose.clicked.connect(self._on_primary_clicked)
        bar_layout.addWidget(self._choose)
        if self._is_auto_cookie:
            self._auto_button = quota_button("自动查询", role="primary")
            self._auto_button.setToolTip("自动读取额度")
            if profile_cfg.adapter == "scnet_cookie":
                self._auto_button.setToolTip("按原选择更新")
                self._switch_source = quota_button("切换到免费额度" if self._plan_sync else "切换到 Token Plan")
                self._switch_source.clicked.connect(self._switch_scnet_source)
                bar_layout.insertWidget(bar_layout.indexOf(self._choose), self._switch_source)
                if self._plan_sync:
                    self._choose.hide()
                    self._auto_button.setToolTip("更新套餐余额")
                self._sync_button = quota_button("定时同步")
                self._sync_button.setToolTip("每分钟后台同步，重启自动恢复")
                self._sync_button.clicked.connect(self._toggle_scnet)
                bar_layout.addWidget(self._sync_button)
                self._background = quota_button("转到后台")
                _bg_sp = self._background.sizePolicy()
                _bg_sp.setRetainSizeWhenHidden(True)
                self._background.setSizePolicy(_bg_sp)
                self._background.clicked.connect(self.reject)
                self._background.hide()
                bar_layout.addWidget(self._background)
            self._auto_button.clicked.connect(self._use_builtin)
            bar_layout.addWidget(self._auto_button)
        root.addWidget(bar)
        canvas = QWidget(self)
        theme.style_widget(canvas, "QWidget#quotaCanvas {background:#0c0e14;}", light=True)
        canvas.setObjectName("quotaCanvas")
        body = QGridLayout(canvas)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        root.addWidget(canvas, 1)
        self._picker = QuotaPicker(model, canvas)
        self._picker.setFixedWidth(ui_px(424))
        self._picker.hide()
        self._picker.selected.connect(self._on_candidate_picked)
        self._picker.input.textChanged.connect(self._validate_manual)
        self._picker.manualRequested.connect(self._validate_manual)
        self._picker.save.clicked.connect(self._on_confirm_save)
        self._picker.cancel.clicked.connect(self._collapse_picker)

        # Create QWebEngineView before QWebEngineProfile and parent QWebEnginePage to the
        # view so Qt destroys the page before the profile during dialog teardown (avoids
        # "Release of profile requested but WebEnginePage still not deleted").
        self._web_view = QWebEngineView(self)

        # Isolated persistent WebEngine profile per provider
        storage_root = userdirs.path("quota_browser_profiles") / safe_profile_dirname(provider_id)
        storage_root.mkdir(parents=True, exist_ok=True)
        self._web_profile = QWebEngineProfile(f"cp-quota-{safe_profile_dirname(provider_id)}", self)
        self._web_profile.setPersistentStoragePath(str(storage_root))
        self._web_profile.setCachePath(str(storage_root / "cache"))
        persistent_enum = getattr(QWebEngineProfile, "PersistentCookiesPolicy", None)
        if persistent_enum is not None:
            self._web_profile.setPersistentCookiesPolicy(persistent_enum.ForcePersistentCookies)

        # Inject passive read-only fetch/XHR observer script at DocumentCreation
        observer = QWebEngineScript()
        observer.setName("cp-quota-observer")
        domains = tuple(d.lower().lstrip(".") for d in profile_cfg.cookie_domains if d)
        observer.setSourceCode(_OBSERVER_JS.replace("__CP_CONSOLE_DOMAINS__", json.dumps(domains)))
        observer.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        observer.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        observer.setRunsOnSubFrames(False)
        self._web_profile.scripts().insert(observer)

        cookie_store = self._web_profile.cookieStore()
        cookie_store.cookieAdded.connect(self._on_cookie_added)
        cookie_store.cookieRemoved.connect(self._on_cookie_removed)
        cookie_store.loadAllCookies()

        class ConsolePage(QWebEnginePage):
            def acceptNavigationRequest(self, url, nav_type, is_main_frame):
                address = url.toString()
                return address == "about:blank" or _console_url_allowed(address, domains)

        self._web_page = ConsolePage(self._web_profile, self._web_view)
        for attr in ("LocalContentCanAccessFileUrls", "LocalContentCanAccessRemoteUrls",
                     "JavascriptCanOpenWindows", "JavascriptCanAccessClipboard", "JavascriptCanPaste",
                     "AllowRunningInsecureContent", "AllowWindowActivationFromJavaScript"):
            flag = getattr(QWebEngineSettings.WebAttribute, attr, None)
            if flag is not None:
                self._web_page.settings().setAttribute(flag, False)
        self._web_view.setPage(self._web_page)
        self._web_view.loadStarted.connect(self._page_started)
        self._web_view.loadFinished.connect(self._sync_load_finished)
        self._web_view.load(QUrl(profile_cfg.login_url))
        body.addWidget(self._web_view, 0, 0, 3, 3)
        body.setRowMinimumHeight(0, ui_px(16))
        body.setColumnMinimumWidth(2, ui_px(16))
        body.setRowStretch(2, 1)
        body.setColumnStretch(0, 1)
        body.addWidget(self._picker, 1, 1, Qt.AlignmentFlag.AlignRight)
        body.setRowStretch(1, 1000)
        self._picker.raise_()

        # Periodic passive drain timer (read-only)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self._poll_captures)
        self._poll_timer.start()

    def _set_web_lifecycle(self, *, active: bool) -> None:
        """Pause Chromium ticks/rasterization while the background sync dialog is hidden and idle."""
        page = getattr(self, "_web_page", None)
        view = getattr(self, "_web_view", None)
        if page is None:
            return
        if not active and (self.isVisible() or getattr(self, "_closing", False)):
            return
        try:
            # QtWebEngine silently ignores Frozen while the child view/page still reports visible.
            if view is not None:
                if active and view.isHidden():
                    view.show()
                elif not active and not view.isHidden():
                    view.hide()
            from PySide6.QtWebEngineCore import QWebEnginePage

            state_enum = getattr(QWebEnginePage, "LifecycleState", None)
            if state_enum is None or not hasattr(page, "setLifecycleState"):
                return
            target = state_enum.Active if active else state_enum.Frozen
            if page.lifecycleState() != target:
                page.setLifecycleState(target)
        except Exception:
            _LOG.debug("切换额度页生命周期状态失败", exc_info=True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._set_web_lifecycle(active=True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not getattr(self, "_closing", False) and not getattr(self, "_restoring", False) and not getattr(self, "_sync_loading", False):
            self._set_web_lifecycle(active=False)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_picker"):
            self._picker.fit_panel()

    def _finalize_close(self) -> None:
        if getattr(self, "_finalized_close", False):
            return
        self._finalized_close = True
        self._closing = True
        for name in ("_poll_timer", "_read_timer", "_sync_timer", "_clear_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                timer.stop()
        if self._clear_profile_on_close:
            pid = self._provider_id
            self.destroyed.connect(
                lambda *_args, _pid=pid: QTimer.singleShot(0, lambda: clear_provider_browser_profile(_pid))
            )

    def _keep_syncing(self) -> bool:
        return bool((self._sync_url or self._restoring or self._sync_pause)
                    and not self._closing and not self._clear_profile_on_close
                    and not self._background.isHidden())

    def reject(self) -> None:
        if self._keep_syncing():
            self.hide()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if self._keep_syncing():
            event.ignore()
            self.hide()
            return
        self._finalize_close()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._finalize_close()
        super().done(result)

    def _on_cookie_added(self, cookie) -> None:
        try:
            domain = str(cookie.domain() or "")
            if not domain_matches(domain, self._profile_cfg.cookie_domains):
                return
            name = bytes(cookie.name()).decode("utf-8", errors="ignore")
            value = bytes(cookie.value()).decode("utf-8", errors="ignore")
            path = str(cookie.path() or "/")
            if not name:
                return
            exp_dt = cookie.expirationDate()
            exp_ms = int(exp_dt.toMSecsSinceEpoch()) if exp_dt and exp_dt.isValid() else 0
            self._captured_cookie_entries[(domain.lower(), path, name)] = {
                "domain": domain,
                "path": path,
                "name": name,
                "value": value,
                "secure": cookie.isSecure(),
                "_expMs": exp_ms,
            }
            self._captured_cookies[name] = value
            self._update_status_text()
        except Exception:
            _LOG.debug("采集 Cookie 失败", exc_info=True)

    def _on_cookie_removed(self, cookie) -> None:
        try:
            domain = str(cookie.domain() or "").lower()
            path = str(cookie.path() or "/")
            name = bytes(cookie.name()).decode("utf-8", errors="ignore")
            value = bytes(cookie.value()).decode("utf-8", errors="ignore")
            if not name:
                return
            key = (domain, path, name)
            existing = self._captured_cookie_entries.get(key)
            if existing is None:
                return
            # Chromium/QtWebEngine emits cookieRemoved(old) AFTER cookieAdded(new) when a server
            # rotates or refreshes an auth cookie (e.g. SCNet Token / jsessionid). Ignore stale removals!
            if existing.get("value") != value:
                return
            exp_dt = cookie.expirationDate()
            exp_ms = int(exp_dt.toMSecsSinceEpoch()) if exp_dt and exp_dt.isValid() else 0
            if exp_ms and existing.get("_expMs") and int(existing["_expMs"]) != exp_ms:
                return
            self._captured_cookie_entries.pop(key, None)
            if not any(k[2] == name for k in self._captured_cookie_entries):
                self._captured_cookies.pop(name, None)
            self._update_status_text()
        except Exception:
            _LOG.debug("移除 Cookie 记录失败", exc_info=True)

    def _set_reading(self, reading: bool) -> None:
        self._reading = reading
        self._choose.setEnabled(not reading)
        self._manual_action.setEnabled(not reading)
        self._clear_button.setEnabled(not reading)
        if self._is_auto_cookie:
            self._auto_button.setEnabled(not reading)
        if reading:
            self._picker.save.setEnabled(False)
            self._read_timer.start(12000)
        else:
            self._read_timer.stop()

    def _page_started(self) -> None:
        if self._closing:
            return
        self._page_epoch += 1
        self._set_reading(False)
        self._api_candidates.clear()
        self._results_evicted = False
        self._raw_captures.clear()
        self._saved_snapshot = None
        self._auto_opened = False
        self._collapse_picker()
        self._reset_clear()

    def _set_status(self, text: str, tone: str = "default") -> None:
        style = {
            "warn": self._STATUS_STYLE_WARN,
            "ok": self._STATUS_STYLE_OK,
        }.get(tone, self._STATUS_STYLE_DEFAULT)
        self._status_lbl.setText(text)
        theme.style_widget(self._status_lbl, style, light=True)

    def _read_failed(self) -> None:
        if self._closing or not self._reading:
            return
        self._page_epoch += 1
        self._set_reading(False)
        self._collapse_picker()
        self._set_status("页面识别未完成，请重试或从「更多」手动录入。")

    def _run_page_script(self, script: str, callback: Callable[[Any], None]) -> None:
        epoch = self._page_epoch

        def deliver(raw: Any) -> None:
            if not self._closing and epoch == self._page_epoch:
                callback(raw)

        try:
            self._web_page.runJavaScript(script, deliver)
        except RuntimeError:
            self._read_failed()

    def resume_scnet(self) -> None:
        self._set_web_lifecycle(active=True)
        self._sync_timer.stop()
        self._sync_pause = ""
        self._sync_url = ""
        self._auto_button.setText("自动查询")
        self._sync_loading = False
        self._restoring = True
        self._sync_wait = 30
        self._background.show()
        self._sync_button.setText("停止同步")
        self._set_status("正在恢复套餐同步…" if self._plan_sync else "正在恢复免费额度同步…")

    def _restore_step(self) -> None:
        self._sync_wait -= 1
        if self._sync_wait <= 0:
            self._retry_scnet_or_stop("未能恢复同步，请打开控制台检查登录。")
            return
        url = self._web_view.url()
        if url.scheme() != "https" or _scnet_needs_login(url):
            return
        # Follow only the console's visible quota navigation, never login or purchase controls.
        self._run_page_script(r"""(() => {
          const plan = PLAN_MODE;
          const pages = [document, ...Array.from(document.querySelectorAll("iframe"))
            .filter(f => f.getClientRects().length).map(f => f.contentDocument).filter(Boolean)];
          const text = pages.map(p => p.body?.innerText || "").join("\n");
          if (/登录已过期|登录状态已失效|请重新登录|扫码登录|密码登录/.test(text)) return "login";
          if (plan ? /套餐\s*Credits\s*用量/i.test(text) :
              text.includes("有可用额度条数") && text.includes("额度余量")) return true;
          for (const label of [plan ? "Token Plan" : "免费额度", "模型服务", "控制台"]) {
            if (label === "Token Plan" && !text.includes("模型用量")) continue;
            if (label === "模型服务" && !text.includes("服务导航")) continue;
            if (label === "控制台" && !text.includes("首页")) continue;
            const item = pages.flatMap(p => Array.from(p.querySelectorAll("a,button,span,div,li,p,label,[role=menuitem]")))
              .reverse().find(el => el.getClientRects().length &&
                el.innerText?.trim().replace(/\s*HOT$/i, "").replace(/\s+/g, " ") === label);
            if (item) { item.click(); return label; }
          }
          return false;
        })()""".replace("PLAN_MODE", json.dumps(self._plan_sync)), self._restore_ready)

    def _restore_ready(self, ready: Any) -> None:
        if ready == "login" and self._restoring:
            self._pause_scnet("login")
            return
        if ready is True and self._restoring:
            self._restoring = False
            self._sync_wait = 12
            self._sync_url = self._web_view.url().toString()
            self._read_sync_page()

    def _read_sync_page(self) -> None:
        if _scnet_needs_login(self._web_view.url()):
            self._pause_scnet("login")
            return
        self._run_page_script(_SCNET_PLAN_JS if self._plan_sync else _SCNET_TABLE_JS, self._sync_scnet)

    def _publish_scnet_issue(self, issue: str) -> None:
        # Only change status. A failed attempt must not advance the balance timestamp.
        try:
            old = scnet_page_snapshot(self._provider_id)
            if not old.get("pageSync") or old.get("syncIssue") == issue:
                return
            if not update_scnet_page_snapshot(self._provider_id, old, dict(
                    old, syncIssue=issue, checkingAfterCall=False)):
                return
        except Exception:
            _LOG.warning("无法更新 SCNet 同步状态")
            return
        invalidate_quota_cache(self._provider_id)
        self.completed.emit(self._provider_id)

    def _pause_scnet(self, issue: str) -> None:
        if not self._keep_syncing():
            self._stop_scnet("请登录后再开启同步。")
            return
        self._page_epoch += 1
        self._sync_timer.stop()
        self._sync_url = ""
        self._sync_loading = self._restoring = False
        self._sync_pause = issue
        self._auto_opened = True
        if issue == "login":
            self._auto_button.setText("登录后恢复")
            self._set_status("请在官网完成登录或验证，再点击「登录后恢复」。")
        else:
            delay = _SCNET_RETRY_MS[self._sync_failures]
            self._sync_failures = min(self._sync_failures + 1, len(_SCNET_RETRY_MS) - 1)
            self._sync_timer.start(delay)
            self._auto_button.setText("立即重试")
            self._set_status("额度页暂不可用。转到后台后自动重试，保留上次余额。")
        self._publish_scnet_issue(issue)
        if not self.isVisible():
            self._set_web_lifecycle(active=False)

    def _retry_scnet_or_stop(self, message: str) -> None:
        if not self._keep_syncing():
            self._stop_scnet(message)
            return
        self._pause_scnet("login" if _scnet_needs_login(self._web_view.url()) else "retry")

    def _recover_scnet(self) -> None:
        if self._closing or not self._sync_pause:
            return
        if _scnet_needs_login(self._web_view.url()):
            self._pause_scnet("login")
            return
        reload_page = self._sync_pause == "retry"
        self.resume_scnet()
        if reload_page:
            self._web_view.load(QUrl(self._profile_cfg.login_url))
        else:
            self._restore_step()

    def _stop_scnet(self, message: str) -> None:
        self._page_epoch += 1
        self._sync_pause = ""
        self._sync_failures = 0
        self._auto_button.setText("自动查询")
        self._check_until = 0.0
        self._next_call_reload = 0.0
        quota_feature.take_scnet_call(self._provider_id)
        self._sync_loading = False
        self._restoring = False
        self._sync_url = ""
        self._background.hide()
        self._sync_timer.stop()
        self._auto_opened = True
        self._sync_button.setText("定时同步")
        self._set_status(message)
        if not self.isVisible():
            self.close()

    def _switch_scnet_source(self) -> None:
        if self._closing or self._reading:
            return
        if self._sync_url or self._restoring or self._sync_pause:
            self._set_status("请先停止当前同步，再切换额度来源。")
            return
        self._page_epoch += 1
        self._collapse_picker()
        self._plan_sync = not self._plan_sync
        self._choose.setVisible(not self._plan_sync)
        self._switch_source.setText("切换到免费额度" if self._plan_sync else "切换到 Token Plan")
        label = "Token Plan" if self._plan_sync else "免费额度"
        self._auto_button.setToolTip(f"读取{label}")
        self._set_status(f"请打开「{label}」，点击自动查询保存，或开启定时同步。")

    def _toggle_scnet(self) -> None:
        if self._sync_url or self._restoring or self._sync_pause:
            old = scnet_page_snapshot(self._provider_id)
            stopped = dict(old, resumeSync=False, checkingAfterCall=False, syncIssue="")
            if old and not update_scnet_page_snapshot(self._provider_id, old, stopped):
                self._set_status("设置已更改，请再次点击停止。")
                return
            self._stop_scnet("已停止同步，保留上次额度。")
            invalidate_quota_cache(self._provider_id)
            self.completed.emit(self._provider_id)
            return
        url = self._web_view.url()
        if url.scheme() != "https" or url.host() != "www.scnet.cn" or self._reading:
            self._stop_scnet("请打开 Token Plan 后再开启同步。" if self._plan_sync else
                             "请打开 SCNet 免费额度页后再开启同步。")
            return
        self._sync_url = url.toString()
        self._sync_button.setText("停止同步")
        self._sync_wait = 5
        self._read_sync_page()

    def _check_scnet_calls(self) -> None:
        # A call during loading stays queued until a new document can be requested.
        # Repeated completions from a tool loop must not keep restarting the load.
        now = time.monotonic()
        if now < self._next_call_reload or self._picker.isVisible():
            return
        called = quota_feature.take_scnet_call(self._provider_id)
        if called is None or called + _SCNET_CHECK_SECONDS <= now:
            return
        self._check_until = called + _SCNET_CHECK_SECONDS
        self._sync_timer.stop()
        self._reload_scnet()

    def _reload_scnet(self) -> None:
        if self._sync_pause == "retry" and not self._closing:
            if self.isVisible():
                self._sync_timer.start(_SCNET_NORMAL_MS)
            else:
                self._recover_scnet()
            return
        if self._closing or not self._sync_url or self._sync_loading:
            return
        if _scnet_needs_login(self._web_view.url()):
            self._pause_scnet("login")
            return
        if not self.isVisible() and self._web_view.url().toString() != self._sync_url:
            self._retry_scnet_or_stop("额度页已跳转。")
            return
        if self._web_view.url().toString() != self._sync_url or self._picker.isVisible() or self._reading:
            self._stop_scnet("页面已切换，定时同步已停止。")
            return
        # reload() returns while the previous document can still answer JS queries.
        # Invalidate reads already in flight and wait for the replacement document.
        self._set_web_lifecycle(active=True)
        self._page_epoch += 1
        self._next_call_reload = time.monotonic() + 8
        self._sync_loading = True
        self._sync_wait = 20
        self._web_view.reload()

    def _sync_load_finished(self, ok: bool) -> None:
        if self._closing:
            return
        if self._sync_pause == "login" and ok and self.isVisible():
            url = self._web_view.url()
            if url.scheme() == "https" and not _scnet_needs_login(url):
                self._recover_scnet()
            return
        if self._restoring and not ok and not self.isVisible():
            self._retry_scnet_or_stop("额度页加载失败。")
            return
        if not self._sync_loading:
            return
        self._sync_loading = False
        if not ok:
            self._retry_scnet_or_stop("额度页加载失败，已保留上次余额。")
            return
        self._sync_wait = 12

    def _sync_scnet(self, raw: Any, *, once: bool = False) -> None:
        if self._closing or self._sync_loading or (not once and (not self._sync_url or self._sync_timer.isActive())):
            return
        if once:
            self._set_reading(False)
        if raw == "login":
            self._pause_scnet("login")
            return
        page = _scnet_plan_snapshot(raw) if self._plan_sync else _scnet_table_snapshot(raw)
        if not once and self._web_view.url().toString() != self._sync_url and not self.isVisible():
            self._retry_scnet_or_stop("额度页已跳转。")
            return
        if (not once and self._web_view.url().toString() != self._sync_url) or self._picker.isVisible():
            self._stop_scnet("页面已切换，定时同步已停止。")
            return
        if not page:
            if once or self._sync_wait <= 0:
                self._retry_scnet_or_stop("未读到完整套餐，请检查 Token Plan。" if self._plan_sync else
                                          "未读到完整免费额度，已停止同步。请检查登录和筛选条件。")
            return
        try:
            old = scnet_page_snapshot(self._provider_id)
            if not old and not self._plan_sync:
                self._stop_scnet("请先选择并保存一次额度。")
                return
            if self._plan_sync and old.get("quotaRecords"):
                page.update(quotaRecords=old["quotaRecords"],
                            freeCapturedAt=old.get("freeCapturedAt", old.get("capturedAt")))
            elif not self._plan_sync and "selectedRecord" in old:
                idx = _match_scnet_grant(old, page["quotaRecords"])
                if idx is None:
                    self._publish_scnet_issue("reselect")
                    self._stop_scnet("原额度无法唯一匹配，已停止同步，请重选。")
                    return
                amount = page["quotaRecords"][idx]["remaining"]
                page = dict(old, quotaRecords=page["quotaRecords"], selectedRecord=idx, amount=amount,
                            headline=f"{amount:,} tok", capturedAt=page["capturedAt"])
            page["pageSync"] = True
            page.pop("syncIssue", None)
            page["resumeSync"] = old.get("resumeSync", False) if once else True
            # Keep the official amount until a debit is visible. Credits cannot
            # be derived from token counts, and a model may have several grants.
            if (time.monotonic() >= self._check_until or page.get("unit") != old.get("unit")
                    or page["amount"] < old.get("amount", page["amount"])):
                self._check_until = 0.0
            page["checkingAfterCall"] = bool(self._check_until)
            if not old:
                self._saved_snapshot = page
                if not self._persist_and_finish(auto_recipes=[], replace_auto_recipes=True, keep_open=True):
                    self._sync_url = ""
                    self._sync_button.setText("定时同步")
                    return
            elif not update_scnet_page_snapshot(self._provider_id, old, page):
                self._stop_scnet("额度设置已变化，已停止同步。")
                return
        except Exception:
            self._retry_scnet_or_stop("无法保存额度，已停止同步。")
            return
        self._auto_opened = True
        if once:
            self._set_status(time.strftime("%H:%M:%S 已更新套餐余额"))
        else:
            self._sync_failures = 0
            self._sync_timer.start(_SCNET_RECHECK_MS if self._check_until else _SCNET_NORMAL_MS)
            self._background.show()
            self._set_status(time.strftime(
                "%H:%M:%S 调用后核对中 · 官网余额暂未变化" if self._check_until else
                "%H:%M:%S 已同步 · 调用后自动核对，平时每分钟更新"))
            if not self.isVisible():
                self._set_web_lifecycle(active=False)
        invalidate_quota_cache(self._provider_id)
        self.completed.emit(self._provider_id)

    def _poll_captures(self) -> None:
        if not self._closing and not self._reading:
            if self._sync_pause:
                return
            if self._restoring:
                self._restore_step()
                return
            if self._sync_url and self._sync_timer.isActive():
                self._check_scnet_calls()
            if self._sync_url and not self._sync_timer.isActive():
                self._sync_wait -= 1
                if self._sync_wait < 0:
                    self._retry_scnet_or_stop("读取额度超时，已保留上次余额。")
                    return
                if self._sync_loading:
                    if self._sync_wait <= 0:
                        self._retry_scnet_or_stop("额度页加载超时，已保留上次余额。")
                    return
                self._read_sync_page()
            if not self.isVisible() and self._sync_url:
                return
            self._run_page_script(_DRAIN_CAPTURES_JS, self._ingest_captures)

    def _ingest_captures(self, raw: Any, *, then=None) -> None:
        if self._closing:
            return
        try:
            items = json.loads(str(raw or "[]"))
        except Exception:
            items = []
        if isinstance(items, list):
            for rec in items:
                if not isinstance(rec, dict):
                    continue
                url = str(rec.get("url") or "")
                method = str(rec.get("method") or "GET")
                if not _console_url_allowed(url, self._profile_cfg.cookie_domains):
                    continue
                if rec.get("status", 200) != 200 or method.upper() not in {"GET", "POST"}:
                    continue
                parts = urlsplit(url)
                stats = "/acx/charge/account/llmapi/resource/list/statistics"
                if self._profile_cfg.adapter == "scnet_cookie" and stats in url:
                    if parts.hostname != "www.scnet.cn" or parts.path != stats or method.upper() != "POST":
                        continue
                req_headers = rec.get("headers") if isinstance(rec.get("headers"), dict) else {}
                safe_h = extract_routing_headers(req_headers)
                if "x-subject-id" in safe_h:
                    self._extra["subjectId"] = safe_h["x-subject-id"]
                body_text = rec.get("body")
                try:
                    payload = json.loads(str(body_text or ""))
                except Exception:
                    continue
                # Keep only the response-derived balance, never the request payload.
                if self._profile_cfg.adapter == "scnet_cookie" and parts.path == stats:
                    parsed_sc = parse_scnet_free_quota(payload)
                    if parsed_sc is not None:
                        self._saved_snapshot = {
                            "selection": "scnet_page",
                            "byModel": parsed_sc["byModel"],
                            "quotaRecords": parsed_sc["quotaRecords"],
                            "headline": parsed_sc["headline"],
                            "amount": parsed_sc["remaining"],
                            "currency": "",
                            "unit": "tokens",
                            "detail": parsed_sc["detail"],
                            "capturedAt": time.time(),
                        }
                if isinstance(payload, (dict, list)):
                    raw_parts = url.split("?", 1)[0].split("#", 1)[0]
                    cap_sig = (method.upper(), raw_parts)
                    if len(self._raw_captures) >= 40 and cap_sig not in self._raw_captures:
                        self._raw_captures.pop(next(iter(self._raw_captures)))
                    self._raw_captures[cap_sig] = {
                        "method": method.upper(),
                        "url": url,
                        "headers": safe_h,
                        "payload": payload,
                    }
                cands = extract_balance_candidates_from_json(
                    url,
                    payload,
                    method=method,
                    req_headers=safe_h,
                    allowed_domains=self._profile_cfg.cookie_domains,
                )
                # A console may change account, filters or page without reloading the view.
                # Keep one result set per endpoint, never a union of old and current queries.
                endpoint = url.partition("?")[0].partition("#")[0]
                for key, previous in list(self._api_candidates.items()):
                    if (previous.get("method") == method.upper()
                            and key[0].partition("?")[0].partition("#")[0] == endpoint):
                        del self._api_candidates[key]
                for c in cands:
                    sig = (str(c["url"]), str(c["jsonPath"]))
                    self._api_candidates[sig] = {**c, "capturedAt": time.time()}
                while len(self._api_candidates) > 500:
                    self._results_evicted = True
                    self._api_candidates.pop(next(iter(self._api_candidates)))
        self._update_status_text()
        if callable(then):
            then()

    def _update_status_text(self) -> None:
        if self._clear_pending or self._reading or self._closing or self._sync_pause or self._picker.manual.isChecked():
            return
        if self._profile_cfg.adapter == "scnet_cookie":
            if not self._picker.isVisible() and not self._auto_opened and not self._restoring:
                self._set_status("打开「Token Plan」查看套餐，点击「自动查询」更新余额。" if self._plan_sync else
                                 "打开「免费额度」页，等列表显示后点击「选择额度」或「自动查询」。")
            return
        count = len(self._api_candidates)
        if count:
            self._set_status("已找到额度，请核对后确认。" if self._picker.isVisible() else "已找到额度，点击「选择额度」查看。")
            if not self._auto_opened and not self._is_auto_cookie:
                self._auto_opened = True
                self._on_primary_clicked()
        elif self._is_auto_cookie and self._captured_cookies:
            self._set_status("登录成功后可自动查询，也可在费用页选择具体额度。")
        else:
            self._set_status("登录后打开费用或套餐页，再点击「选择额度」。")

    def _open_manual(self) -> None:
        if self._closing or self._reading:
            return
        self._auto_opened = True
        self._picker.show()
        self._picker.raise_()
        self._picker.manual.setChecked(True)
        self._set_status("只保存本次输入的数值。")
        self._picker.input.setFocus()

    def _confirm_clear(self) -> None:
        if not self._clear_pending:
            self._clear_pending = True
            self._set_status("将清除当前提供商的登录记录和已选额度。再次点击确认。")
            self._clear_button.setText("确认清除")
            self._clear_timer.start(5000)
            return
        self._clear_timer.stop()
        self._clear_button.setText("清除登录")
        self._clear_pending = False
        self._on_clear_clicked()

    def _reset_clear(self) -> None:
        self._clear_timer.stop()
        self._clear_button.setText("清除登录")
        self._clear_pending = False
        self._update_status_text()

    def _collapse_picker(self) -> None:
        if self._reading:
            self._page_epoch += 1
            self._set_reading(False)
        self._picker.hide()
        self._picker.reset()
        self._choose.setText("选择额度")
        self._selected = None
        self._update_status_text()

    def _on_clear_clicked(self) -> None:
        self._captured_cookies.clear()
        self._captured_cookie_entries.clear()
        self._extra.clear()
        self._page_started()
        self._clear_profile_on_close = True
        try:
            self._web_profile.cookieStore().deleteAllCookies()
            self._web_profile.clearHttpCache()
            self._web_page.runJavaScript(
                "try { localStorage.clear(); sessionStorage.clear(); } catch (_) {}"
            )
        except Exception:
            pass
        clear_provider_cookies(self._provider_id)
        clear_provider_browser_profile(self._provider_id)
        invalidate_quota_cache(self._provider_id)
        self.completed.emit(self._provider_id)
        self.reject()

    def _on_export_schema_clicked(self) -> None:
        def _after_drain() -> None:
            if self._closing:
                return
            cleaned = sanitize_captures_for_schema(
                list(self._raw_captures.values()),
                allowed_domains=self._profile_cfg.cookie_domains,
                max_endpoints=12,
            )
            if not cleaned:
                self._set_status("⚠ 暂未捕获到相关接口，先点开免费额度/代金券页再点「复制结构」", tone="warn")
                return
            blob = json.dumps(
                {"provider": self._provider_name, "endpoints": cleaned},
                ensure_ascii=False,
                indent=2,
            )
            if len(blob) > 16000:
                blob = blob[:16000] + "\n... (truncated)"
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(blob)
            self._set_status(
                f"✓ 已复制 {len(cleaned)} 个脱敏接口结构（无 Cookie/密钥），直接粘贴发我即可",
                tone="ok",
            )

        self._run_page_script(_DRAIN_CAPTURES_JS, lambda raw: self._ingest_captures(raw, then=_after_drain))

    def _use_builtin(self) -> None:
        if self._reading or self._closing:
            return
        if self._profile_cfg.adapter == "scnet_cookie":
            if self._sync_pause:
                self._recover_scnet()
                return
            if self._restoring:
                return
            if self._sync_url:
                self._sync_timer.stop()
                self._set_status("正在刷新额度…")
                self._reload_scnet()
                return
            if self._plan_sync:
                url = self._web_view.url()
                if url.scheme() != "https" or url.host() != "www.scnet.cn":
                    self._set_status("请先打开 SCNet 的 Token Plan 页面。")
                    return
                self._set_reading(True)
                self._set_status("正在核对套餐余额…")
                self._run_page_script(_SCNET_PLAN_JS, lambda raw: self._sync_scnet(raw, once=True))
                return
            self._set_reading(True)
            self._set_status("正在核对免费额度表格…")
            self._run_page_script(_DRAIN_CAPTURES_JS, lambda data: self._ingest_captures(
                data, then=lambda: self._run_page_script(_SCNET_TABLE_JS, self._finish_scnet_table),
            ))
            return
        if not self._captured_cookies:
            self._set_status("请先在控制台完成登录。")
            return
        self._set_reading(True)

        def finish() -> None:
            if self._closing:
                return
            self._set_reading(False)
            self._saved_snapshot = None
            self._persist_and_finish(auto_recipes=[], replace_auto_recipes=True)

        self._run_page_script(_DRAIN_CAPTURES_JS, lambda raw: self._ingest_captures(raw, then=finish))

    def _finish_scnet_table(self, raw: Any, *, preview: bool = False) -> None:
        self._set_reading(False)
        self._auto_opened = True
        self._collapse_picker()
        snapshot = _scnet_table_snapshot(raw)
        if snapshot is None:
            self._set_status("请打开「免费额度」，清除筛选并等全部可用记录显示后重试。")
            return
        if preview:
            self._choose.setText("重新识别")
            self._picker.populate([
                {
                    "sourceKind": "scnet_table", "label": "免费额度", "replayable": False,
                    "unit": "tokens", "currency": "", "amount": row["remaining"],
                    "headline": format_quota_value(row["remaining"], "", "tokens"),
                    "capturedAt": snapshot["capturedAt"], "quotaRecords": snapshot["quotaRecords"],
                    "selectedRecord": index,
                    "meta": {"models": [row["model"]], "scope": row["model"], "expireTime": row["expiry"]},
                }
                for index, row in enumerate(snapshot["quotaRecords"])
            ])
            self._picker.show()
            self._picker.raise_()
            self._set_status("为此提供商选一条额度。其他记录会保留在明细里。")
            return
        previous = scnet_page_snapshot(self._provider_id)
        if "selectedRecord" in previous:
            rows = snapshot["quotaRecords"]
            idx = _match_scnet_grant(previous, rows)
            if idx is None:
                self._set_status("原额度已失效或有重复记录，请点击「选择额度」重新确认。")
                return
            amount = rows[idx]["remaining"]
            snapshot = dict(previous, quotaRecords=rows, selectedRecord=idx, amount=amount,
                            headline=format_quota_value(amount, "", "tokens"), capturedAt=snapshot["capturedAt"])
        self._saved_snapshot = snapshot
        self._persist_and_finish(auto_recipes=[], replace_auto_recipes=True)

    def _on_primary_clicked(self) -> None:
        if self._reading or self._closing:
            return
        self._set_reading(True)
        self._auto_opened = True
        self._choose.setText("识别中…")
        self._set_status("正在整理当前页面的额度…")

        def after_drain() -> None:
            if self._profile_cfg.adapter == "scnet_cookie":
                self._run_page_script(_SCNET_TABLE_JS, lambda raw: self._finish_scnet_table(raw, preview=True))
                return
            self._run_page_script(
                _BALANCE_EXTRACT_JS,
                lambda raw: self._show_confirm_bar(raw, list(self._api_candidates.values())),
            )

        self._run_page_script(_DRAIN_CAPTURES_JS, lambda raw: self._ingest_captures(raw, then=after_drain))

    def _show_confirm_bar(self, dom_raw: Any, api_list: list[dict[str, Any]]) -> None:
        if self._closing:
            return
        self._set_reading(False)
        self._choose.setText("重新识别")
        try:
            parsed = json.loads(str(dom_raw or "{}"))
        except ValueError:
            parsed = {}
        dom = parsed.get("candidates") if isinstance(parsed, dict) else None
        merged = list(api_list)
        for c in dom if isinstance(dom, list) else ():
            if not isinstance(c, dict):
                continue
            parsed_amount = parse_manual_balance(str(c.get("raw") or ""))
            if not parsed_amount or not parsed_amount["unit"]:
                continue
            label = str(c.get("label") or "页面额度")
            if parsed_amount["unit"] == "currency" and re.search(r"积分|点数|次数|tokens?|points?", label, re.I):
                continue
            merged.append({**parsed_amount, "label": label, "sourceKind": "dom", "replayable": False})
        # Only entries with a stable binding can be refreshed after closing this dialog.
        self._picker.populate([
            {**c, "partialResults": self._results_evicted or c.get("partialResults"),
             "replayable": bool(c.get("replayable") and self._captured_cookies and recipe_from_candidate(c))}
            for c in merged
        ])
        self._picker.show()
        self._picker.raise_()
        self._set_status("请核对额度。切换页面后可重新识别。")

    def _on_candidate_picked(self, candidate: dict[str, Any] | None) -> None:
        self._selected = candidate
        if not candidate:
            return
        picker = self._picker
        automatic = bool(candidate.get("replayable"))
        action = "确认使用" if automatic else "保存快照"
        picker.save.setText(f"确认合计 · {action}" if candidate.get("mode") == "sum" else action)
        picker.save.setEnabled(not self._reading)
        meta = candidate.get("meta") or {}
        expiry = meta.get("expireTime")
        hint = "刷新时按编号更新" if candidate.get("matchValue") else "刷新时更新此额度"
        if candidate.get("mode") == "sum":
            hint = "合计可能包含其他产品的额度，请核对适用范围"
        if not automatic:
            hint = "仅保存本次数值，后续需手动更新"
        if candidate.get("sourceKind") == "scnet_table":
            hint = f"剩余 {candidate['amount']:,} Token · 仅保存本次快照"
        picker.help.setText(f"{expiry} 到期  ·  {hint}" if expiry else hint)
        picker.help.setToolTip(describe_candidate_binding(candidate))

    def _validate_manual(self) -> None:
        picker = self._picker
        if not picker.manual.isChecked():
            return
        text = picker.input.text().strip()
        valid = parse_manual_balance(text) is not None
        picker.help.setText("手动录入仅保存当前数值。以后需手动更新。")
        picker.save.setText("保存手动快照")
        picker.save.setEnabled(valid and not self._reading)
        picker.error.setText("请只填写一个数值及对应的币种或单位。")
        picker.error.setVisible(bool(text) and not valid)

    def _on_confirm_save(self) -> None:
        picker = self._picker
        if self._closing or self._reading or not picker.save.isEnabled():
            return
        recipe = None
        if picker.manual.isChecked():
            snap = parse_manual_balance(picker.input.text().strip())
            if snap is None:
                return
            detail = "手动快照"
        else:
            cand = self._selected
            if cand is None or picker.list.currentRow() < 0:
                return
            if cand.get("sourceKind") == "api":
                key = (str(cand.get("url")), str(cand.get("jsonPath")))
                latest = self._api_candidates.get(key)
                if latest is None or (cand.get("replayable") and not latest.get("replayable")) or any(
                    cand.get(k) != latest.get(k) for k in (
                        "amount", "unit", "currency", "divisor", "matchField", "matchValue", "meta",
                        "mode", "method", "headers", "listPath", "valuePath", "totalPath", "usedPath",
                    )
                ):
                    picker.error.setText("记录已变化，请重新识别后再选择。")
                    picker.error.show()
                    picker.save.setEnabled(False)
                    return
                if cand.get("replayable"):
                    if not self._captured_cookies:
                        picker.error.setText("登录状态已变化，请重新登录并识别额度。")
                        picker.error.show()
                        picker.save.setEnabled(False)
                        return
                    recipe = recipe_from_candidate(cand, pinned=True)
            snap = {key: cand.get(key) for key in ("headline", "amount", "currency", "unit", "capturedAt")}
            if cand.get("sourceKind") == "scnet_table":
                snap.update(quotaRecords=cand["quotaRecords"], selectedRecord=cand["selectedRecord"])
            detail = str(cand.get("label") or "额度")
            identity = candidate_description(cand)
            if identity:
                detail += f" · {identity}"
            if recipe:
                recipe["label"] = detail
        picker.save.setEnabled(False)
        self._saved_snapshot = {**snap, "detail": detail, "selection": "binding" if recipe else "snapshot"}
        self._persist_and_finish(auto_recipes=[recipe] if recipe else [], replace_auto_recipes=True)

    def _persist_and_finish(
        self,
        *,
        auto_recipes: list[dict[str, Any]] | None = None,
        replace_auto_recipes: bool = False,
        keep_open: bool = False,
    ) -> bool:
        self._clear_profile_on_close = False
        entries: list[dict[str, Any]] = []
        for e in self._captured_cookie_entries.values():
            item: dict[str, Any] = {
                "domain": str(e.get("domain") or ""),
                "path": str(e.get("path") or "/"),
                "name": str(e.get("name") or ""),
                "value": str(e.get("value") or ""),
                "secure": bool(e.get("secure", True)),
            }
            exp_ms = e.get("_expMs")
            if isinstance(exp_ms, (int, float)) and exp_ms > 0:
                item["expiresAt"] = float(exp_ms) / 1000.0
            entries.append(item)
        cookie_header = format_cookie_header(self._captured_cookies)
        primary_domain = self._profile_cfg.cookie_domains[0] if self._profile_cfg.cookie_domains else ""
        try:
            save_provider_cookies(
                self._provider_id,
                cookie_header,
                cookie_entries=entries or None,
                domain=primary_domain,
                console_url=self._profile_cfg.login_url,
                extra=self._extra or None,
                snapshot=self._saved_snapshot,
                auto_recipes=auto_recipes,
                replace_auto_recipes=replace_auto_recipes,
            )
        except Exception as exc:
            self._picker.error.setText(f"保存失败，请重试（{type(exc).__name__}）")
            self._picker.error.show()
            self._picker.show()
            self._picker.save.setEnabled(bool(self._selected or self._picker.manual.isChecked()))
            return False
        if not keep_open:
            invalidate_quota_cache(self._provider_id)
            self.completed.emit(self._provider_id)
            self.accept()
        return True
