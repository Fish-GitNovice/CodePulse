"""Self-contained HTML authorization page for the local SSO server.

Monochrome obsidian / alabaster dual-theme design with interactive drafting
canvas, spotlight bezel card, and view-transition theme toggle. Uses system
fonts only (zero bundled font bloat); the theme follows the OS on first visit
and the user's choice is remembered in ``localStorage``.
"""

from __future__ import annotations

import json
from typing import Any

AUTHORIZE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark light">
<meta name="theme-color" id="meta-theme-color" content="#050507">
<title>CodePulse · 账号授权</title>
<script>/*THEME_INIT*/(function(){try{var t=localStorage.getItem("cp-auth-theme");if(t!=="light"&&t!=="dark"){t=window.matchMedia&&matchMedia("(prefers-color-scheme: light)").matches?"light":"dark";}document.documentElement.setAttribute("data-theme",t);}catch(e){document.documentElement.setAttribute("data-theme","dark");}})();</script>
<style>
  /* ==========================================================================
     1. Bulletproof Dual-Theme Tokens (NO prefers-color-scheme media overrides)
     ========================================================================== */
  :root,
  html[data-theme="dark"],
  :root[data-theme="dark"] {
    color-scheme: dark;
    background-color: #050507;

    --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "Microsoft YaHei UI", sans-serif;
    --font-display: "Inter Display", "Inter", -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI Variable Display", "Segoe UI", "PingFang SC", "Noto Sans SC", "Microsoft YaHei UI", sans-serif;
    --ease-out: cubic-bezier(0.16, 1, 0.3, 1);
    --ease-spring: cubic-bezier(0.32, 1.28, 0.56, 1);

    /* Obsidian Studio — Dark */
    --bg: #040406;
    --cyclorama:
      radial-gradient(62% 50% at 50% -10%, rgba(218, 226, 245, 0.11) 0%, rgba(155, 168, 196, 0.03) 45%, transparent 78%),
      radial-gradient(50% 42% at 50% 108%, rgba(155, 168, 196, 0.05) 0%, transparent 74%);
    --caustic-1: linear-gradient(125deg, transparent 10%, rgba(220, 230, 255, 0.035) 48%, rgba(255, 255, 255, 0.015) 56%, transparent 86%);
    --caustic-2: linear-gradient(235deg, transparent 12%, rgba(190, 204, 238, 0.032) 48%, transparent 86%);
    --vignette: radial-gradient(84% 80% at 50% 48%, transparent 46%, rgba(0, 0, 0, 0.72) 100%);
    --grain-op: 0.032;
    --grain-blend: screen;

    /* Card — Machined Obsidian Glass */
    --card-bg: linear-gradient(180deg, rgba(22, 23, 28, 0.82) 0%, rgba(10, 10, 13, 0.92) 100%);
    --card-blur: blur(32px) saturate(145%);
    --card-bezel-base: rgba(255, 255, 255, 0.09);
    --card-bezel-spot: rgba(255, 255, 255, 0.56);
    --card-bezel-spot-2: rgba(210, 220, 244, 0.22);
    --card-glare: rgba(255, 255, 255, 0.048);
    --card-rim-top: linear-gradient(90deg, transparent 8%, rgba(255, 255, 255, 0.44) 50%, transparent 92%);
    --card-rim-travel: linear-gradient(90deg, transparent 0%, rgba(255, 255, 255, 0.92) 50%, transparent 100%);
    --card-shadow:
      0 56px 110px -28px rgba(0, 0, 0, 0.95),
      0 20px 44px -14px rgba(0, 0, 0, 0.70),
      inset 0 1px 0 rgba(255, 255, 255, 0.09);
    --card-shadow-focus:
      0 62px 124px -26px rgba(0, 0, 0, 0.97),
      0 24px 52px -12px rgba(0, 0, 0, 0.76),
      0 0 60px -18px rgba(220, 230, 255, 0.08),
      inset 0 1px 0 rgba(255, 255, 255, 0.13);
    --tick-color: rgba(255, 255, 255, 0.22);

    /* Typography & Accents */
    --ink: #F8F8FA;
    --ink-2: #C9CBD4;
    --ink-3: #8C8F9B;
    --ink-4: #5C5F6A;
    --title: linear-gradient(180deg, #FFFFFF 28%, #A6AAB8 100%);
    --hairline: rgba(255, 255, 255, 0.08);
    --halo-ring: rgba(255, 255, 255, 0.09);
    --halo-glow: radial-gradient(circle, rgba(220, 228, 248, 0.10) 0%, transparent 70%);
    --orbit-a: rgba(255, 255, 255, 0.58);
    --orbit-b: rgba(255, 255, 255, 0.06);
    --icon-pedestal: 0 18px 34px -8px rgba(0, 0, 0, 0.80), 0 4px 10px rgba(0, 0, 0, 0.50);

    /* Theme Capsule */
    --chip-bg: rgba(255, 255, 255, 0.05);
    --chip-border: rgba(255, 255, 255, 0.10);
    --chip-thumb: linear-gradient(180deg, rgba(255, 255, 255, 0.20), rgba(255, 255, 255, 0.09));
    --chip-thumb-shadow: 0 2px 8px rgba(0, 0, 0, 0.55), inset 0 1px 0 rgba(255, 255, 255, 0.18);

    /* Segmented Tabs */
    --tab-track: rgba(0, 0, 0, 0.48);
    --tab-track-border: rgba(255, 255, 255, 0.065);
    --tab-track-inset: inset 0 1px 2px rgba(0, 0, 0, 0.55);
    --tab-active: linear-gradient(180deg, rgba(255, 255, 255, 0.16), rgba(255, 255, 255, 0.08));
    --tab-active-shadow: 0 2px 10px rgba(0, 0, 0, 0.5), 0 0 0 0.5px rgba(255, 255, 255, 0.12), inset 0 1px 0 rgba(255, 255, 255, 0.18);

    /* Recessed Inputs */
    --field-bg: rgba(0, 0, 0, 0.44);
    --field-bg-hover: rgba(0, 0, 0, 0.52);
    --field-bg-focus: rgba(0, 0, 0, 0.62);
    --field-border: rgba(255, 255, 255, 0.09);
    --field-border-hover: rgba(255, 255, 255, 0.18);
    --field-border-focus: rgba(255, 255, 255, 0.44);
    --field-inset: inset 0 1px 2px rgba(0, 0, 0, 0.52);
    --field-ring: 0 0 0 3.5px rgba(255, 255, 255, 0.07);

    /* Buttons */
    --btn-bg: linear-gradient(180deg, #FFFFFF 0%, #E0E2E8 100%);
    --btn-ink: #09090B;
    --btn-shadow: 0 1px 2px rgba(0, 0, 0, 0.55), 0 14px 30px -12px rgba(255, 255, 255, 0.30), inset 0 1px 0 #FFFFFF;
    --btn-shadow-hover: 0 1px 2px rgba(0, 0, 0, 0.55), 0 18px 36px -12px rgba(255, 255, 255, 0.40), inset 0 1px 0 #FFFFFF;
    --btn-spot: rgba(255, 255, 255, 0.65);
    --btn-sheen: linear-gradient(105deg, transparent 28%, rgba(255, 255, 255, 0.85) 50%, transparent 72%);
    --btn2-bg: rgba(255, 255, 255, 0.045);
    --btn2-bg-hover: rgba(255, 255, 255, 0.09);
    --btn2-border: rgba(255, 255, 255, 0.11);
    --btn2-ink: #F2F2F5;

    --subtle: rgba(255, 255, 255, 0.06);
    --avatar-bg: linear-gradient(145deg, #3D414D 0%, #16171C 100%);
    --avatar-ink: #F7F7FA;
    --jade: #34D399;
    --jade-soft: rgba(52, 211, 153, 0.22);
    --danger: #F2A1A1;
    --danger-rim: rgba(248, 113, 113, 0.55);
    --danger-bg: rgba(239, 68, 68, 0.085);
    --danger-border: rgba(248, 113, 113, 0.24);
    --ok: #F8F8FA;

    --str-1: #DC8C8C;
    --str-2: #D4B483;
    --str-3: #A1B0C6;
    --str-4: #34D399;
  }

  html[data-theme="light"],
  :root[data-theme="light"] {
    color-scheme: light;
    background-color: #F2F4F8;

    /* Optical Alabaster Gallery — Light */
    --bg: #EDF0F5;
    --cyclorama:
      radial-gradient(64% 48% at 50% -6%, #FFFFFF 0%, rgba(255, 255, 255, 0.72) 42%, transparent 76%),
      linear-gradient(180deg, #FFFFFF 0%, #F4F6FA 48%, #E4E8F1 100%);
    --caustic-1: linear-gradient(125deg, transparent 8%, rgba(100, 116, 139, 0.045) 42%, rgba(255, 255, 255, 0.68) 54%, transparent 84%);
    --caustic-2: linear-gradient(235deg, transparent 10%, rgba(255, 255, 255, 0.68) 46%, rgba(100, 116, 139, 0.045) 58%, transparent 86%);
    --vignette: radial-gradient(88% 82% at 50% 48%, transparent 52%, rgba(100, 116, 139, 0.14) 100%);
    --grain-op: 0.024;
    --grain-blend: multiply;

    /* Card — Frosted Optical Glass */
    --card-bg: linear-gradient(180deg, rgba(255, 255, 255, 0.92) 0%, rgba(248, 250, 253, 0.82) 100%);
    --card-blur: blur(36px) saturate(175%);
    --card-bezel-base: rgba(15, 23, 42, 0.095);
    --card-bezel-spot: rgba(15, 23, 42, 0.36);
    --card-bezel-spot-2: rgba(255, 255, 255, 0.95);
    --card-glare: rgba(255, 255, 255, 0.62);
    --card-rim-top: linear-gradient(90deg, transparent 6%, #FFFFFF 50%, transparent 94%);
    --card-rim-travel: linear-gradient(90deg, transparent 0%, rgba(15, 23, 42, 0.32) 42%, rgba(255, 255, 255, 1) 52%, transparent 100%);
    --card-shadow:
      0 1px 1px rgba(15, 23, 42, 0.04),
      0 4px 10px -2px rgba(15, 23, 42, 0.05),
      0 18px 36px -12px rgba(15, 23, 42, 0.09),
      0 48px 96px -28px rgba(15, 23, 42, 0.16),
      inset 0 1px 0 rgba(255, 255, 255, 0.95),
      inset 0 -1px 0 rgba(15, 23, 42, 0.03);
    --card-shadow-focus:
      0 1px 2px rgba(15, 23, 42, 0.05),
      0 6px 14px -2px rgba(15, 23, 42, 0.06),
      0 22px 42px -12px rgba(15, 23, 42, 0.11),
      0 54px 104px -24px rgba(15, 23, 42, 0.19),
      inset 0 1px 0 rgba(255, 255, 255, 1),
      inset 0 -1px 0 rgba(15, 23, 42, 0.04);
    --tick-color: rgba(15, 23, 42, 0.19);

    /* Typography & Accents */
    --ink: #09090B;
    --ink-2: #363942;
    --ink-3: #646875;
    --ink-4: #999DA8;
    --title: linear-gradient(180deg, #09090B 24%, #4A4D58 100%);
    --hairline: rgba(15, 23, 42, 0.09);
    --halo-ring: rgba(15, 23, 42, 0.12);
    --halo-glow: radial-gradient(circle, rgba(130, 146, 178, 0.15) 0%, transparent 70%);
    --orbit-a: rgba(15, 23, 42, 0.56);
    --orbit-b: rgba(15, 23, 42, 0.06);
    --icon-pedestal:
      0 20px 32px -10px rgba(15, 23, 42, 0.34),
      0 6px 14px -4px rgba(15, 23, 42, 0.18),
      0 1px 2px rgba(15, 23, 42, 0.12);

    /* Theme Capsule */
    --chip-bg: rgba(255, 255, 255, 0.80);
    --chip-border: rgba(15, 23, 42, 0.10);
    --chip-thumb: #FFFFFF;
    --chip-thumb-shadow: 0 2px 6px rgba(15, 23, 42, 0.14), 0 0 0 0.5px rgba(15, 23, 42, 0.08);

    /* Segmented Tabs */
    --tab-track: rgba(15, 23, 42, 0.055);
    --tab-track-border: rgba(15, 23, 42, 0.06);
    --tab-track-inset: inset 0 1px 2px rgba(15, 23, 42, 0.055);
    --tab-active: #FFFFFF;
    --tab-active-shadow: 0 2px 8px rgba(15, 23, 42, 0.12), 0 1px 2px rgba(15, 23, 42, 0.06), 0 0 0 0.5px rgba(15, 23, 42, 0.08);

    /* Recessed Inputs */
    --field-bg: rgba(15, 23, 42, 0.035);
    --field-bg-hover: rgba(15, 23, 42, 0.052);
    --field-bg-focus: #FFFFFF;
    --field-border: rgba(15, 23, 42, 0.11);
    --field-border-hover: rgba(15, 23, 42, 0.21);
    --field-border-focus: #111216;
    --field-inset: inset 0 1.5px 2.5px rgba(15, 23, 42, 0.04);
    --field-ring: 0 0 0 3.5px rgba(15, 23, 42, 0.07), 0 8px 18px -8px rgba(15, 23, 42, 0.10);

    /* Buttons */
    --btn-bg: linear-gradient(180deg, #2A2C34 0%, #09090B 100%);
    --btn-ink: #FAFAFC;
    --btn-shadow:
      0 12px 26px -10px rgba(9, 9, 11, 0.48),
      0 2px 6px rgba(9, 9, 11, 0.18),
      inset 0 1px 0 rgba(255, 255, 255, 0.22);
    --btn-shadow-hover:
      0 16px 32px -10px rgba(9, 9, 11, 0.56),
      0 4px 10px rgba(9, 9, 11, 0.22),
      inset 0 1px 0 rgba(255, 255, 255, 0.28);
    --btn-spot: rgba(255, 255, 255, 0.26);
    --btn-sheen: linear-gradient(105deg, transparent 28%, rgba(255, 255, 255, 0.28) 50%, transparent 72%);
    --btn2-bg: #FFFFFF;
    --btn2-bg-hover: #F5F6F9;
    --btn2-border: rgba(15, 23, 42, 0.13);
    --btn2-ink: #111216;

    --subtle: rgba(15, 23, 42, 0.055);
    --avatar-bg: linear-gradient(145deg, #2B2E38 0%, #09090B 100%);
    --avatar-ink: #FAFAFC;
    --jade: #059669;
    --jade-soft: rgba(5, 150, 105, 0.20);
    --danger: #B42318;
    --danger-rim: rgba(217, 45, 32, 0.48);
    --danger-bg: rgba(217, 45, 32, 0.055);
    --danger-border: rgba(217, 45, 32, 0.18);
    --ok: #09090B;

    --str-1: #C84B41;
    --str-2: #B88635;
    --str-3: #4E5E7A;
    --str-4: #059669;
  }

  /* ==========================================================================
     2. Base Layout
     ========================================================================== */
  *, *::before, *::after { box-sizing: border-box; }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100%;
    font-family: var(--font-sans);
    font-feature-settings: "cv02", "cv03", "cv04", "cv11", "ss01";
    background: var(--bg);
    color: var(--ink);
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    text-rendering: optimizeLegibility;
    transition: background-color 0.35s ease, color 0.25s ease;
  }

  body {
    position: relative;
    min-height: 100vh;
    min-height: 100dvh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: 86px 16px 76px;
    overflow-x: hidden;
  }

  ::selection { background: var(--ink); color: var(--bg); }

  /* ==========================================================================
     3. Seamless Open-Space Infinity Stage (ZERO Bottom Half-Arc)
     ========================================================================== */
  .bg-stage {
    position: fixed;
    inset: 0;
    pointer-events: none;
    overflow: hidden;
    z-index: 0;
    background: var(--bg);
    transition: background-color 0.35s ease;
  }
  .bg-cyclorama {
    position: absolute;
    inset: -4%;
    background: var(--cyclorama);
  }
  .bg-caustics {
    position: absolute;
    inset: 0;
    overflow: hidden;
  }
  .caustic {
    position: absolute;
    will-change: transform;
    filter: blur(44px);
    pointer-events: none;
  }
  .caustic-1 {
    top: -30%;
    left: -14%;
    width: 66vw;
    min-width: 520px;
    height: 150vh;
    background: var(--caustic-1);
    animation: causticDrift1 22s ease-in-out infinite alternate;
  }
  .caustic-2 {
    top: -26%;
    right: -16%;
    width: 62vw;
    min-width: 480px;
    height: 145vh;
    background: var(--caustic-2);
    animation: causticDrift2 26s ease-in-out infinite alternate;
  }
  @keyframes causticDrift1 {
    0% { transform: translate3d(-4%, -2%, 0) rotate(-7deg) scale(1); }
    100% { transform: translate3d(9%, 4%, 0) rotate(2deg) scale(1.06); }
  }
  @keyframes causticDrift2 {
    0% { transform: translate3d(5%, -3%, 0) rotate(8deg) scale(1.04); }
    100% { transform: translate3d(-8%, 5%, 0) rotate(-2deg) scale(0.98); }
  }

  #bg-canvas {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    display: block;
  }
  .bg-grain {
    position: absolute;
    inset: 0;
    opacity: var(--grain-op);
    mix-blend-mode: var(--grain-blend);
    background-image: url("data:image/svg+xml,%3Csvg viewBox='0 0 240 240' xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.82' numOctaves='3' stitchTiles='stitch'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E");
    background-size: 240px 240px;
  }
  .bg-vignette {
    position: absolute;
    inset: 0;
    background: var(--vignette);
  }

  .stage-tick {
    position: fixed;
    width: 10px;
    height: 10px;
    border-color: var(--tick-color);
    border-style: solid;
    border-width: 0;
    pointer-events: none;
    z-index: 1;
    opacity: 0.55;
  }
  .stage-tick.tl { top: 20px; left: 20px; border-top-width: 1px; border-left-width: 1px; }
  .stage-tick.tr { top: 20px; right: 20px; border-top-width: 1px; border-right-width: 1px; }
  .stage-tick.bl { bottom: 20px; left: 20px; border-bottom-width: 1px; border-left-width: 1px; }
  .stage-tick.br { bottom: 20px; right: 20px; border-bottom-width: 1px; border-right-width: 1px; }

  /* ==========================================================================
     4. Top Bar & Bulletproof Theme Switch Pill
     ========================================================================== */
  .topbar {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    z-index: 50;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 24px 32px;
    pointer-events: none;
  }
  .topbar > * { pointer-events: auto; }

  .wordmark {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    font-family: var(--font-display);
    font-size: 14px;
    font-weight: 600;
    letter-spacing: -0.015em;
    color: var(--ink);
    animation: fadeIn 0.6s var(--ease-out) 0.08s both;
  }
  .wordmark-icon {
    width: 24px;
    height: 24px;
    border-radius: 6px;
    overflow: hidden;
    box-shadow: 0 4px 12px -3px rgba(0, 0, 0, 0.38);
  }
  .wordmark-icon svg { width: 24px; height: 24px; display: block; }
  .wordmark-divider {
    width: 1px;
    height: 12px;
    background: var(--hairline);
    margin: 0 1px;
  }
  .wordmark small {
    font-size: 10.5px;
    font-weight: 600;
    color: var(--ink-3);
    letter-spacing: 0.14em;
  }

  .theme-switch {
    position: relative;
    z-index: 51;
    display: inline-grid;
    grid-template-columns: 1fr 1fr;
    padding: 3px;
    border-radius: 999px;
    background: var(--chip-bg);
    border: 1px solid var(--chip-border);
    -webkit-backdrop-filter: blur(22px);
    backdrop-filter: blur(22px);
    box-shadow: 0 2px 10px -4px rgba(15, 23, 42, 0.16);
    pointer-events: auto;
    animation: fadeIn 0.6s var(--ease-out) 0.08s both;
  }
  .theme-switch::before {
    content: "";
    position: absolute;
    top: 3px;
    bottom: 3px;
    left: 3px;
    width: calc(50% - 3px);
    border-radius: 999px;
    background: var(--chip-thumb);
    box-shadow: var(--chip-thumb-shadow);
    transform: translateX(0%);
    transition: transform 0.38s var(--ease-spring);
    pointer-events: none;
  }
  html[data-theme="light"] .theme-switch::before { transform: translateX(0%); }
  html[data-theme="dark"] .theme-switch::before { transform: translateX(100%); }

  .theme-switch button {
    position: relative;
    z-index: 2;
    width: 34px;
    height: 28px;
    border: 0;
    padding: 0;
    background: transparent;
    color: var(--ink-4);
    display: grid;
    place-items: center;
    border-radius: 999px;
    cursor: pointer;
    transition: color 0.22s ease;
  }
  .theme-switch button:hover { color: var(--ink-2); }
  .theme-switch button[aria-pressed="true"] { color: var(--ink); }
  .theme-switch svg {
    width: 14px;
    height: 14px;
    transition: transform 0.42s var(--ease-spring), opacity 0.24s ease;
  }
  .theme-switch button[aria-pressed="false"] svg { transform: scale(0.84) rotate(-18deg); opacity: 0.72; }
  .theme-switch button[aria-pressed="true"] svg { transform: scale(1) rotate(0deg); opacity: 1; }

  /* ==========================================================================
     5. Machined Centerpiece Card (Flat, Crisp, Spotlight Bezel)
     ========================================================================== */
  .card {
    --mx: 50%;
    --my: 0%;
    --spot-op: 0;
    position: relative;
    z-index: 2;
    width: 100%;
    max-width: 412px;
    background: var(--card-bg);
    -webkit-backdrop-filter: var(--card-blur);
    backdrop-filter: var(--card-blur);
    border-radius: 26px;
    padding: 40px 36px 30px;
    box-shadow: var(--card-shadow);
    overflow: hidden;
    transition: box-shadow 0.4s var(--ease-out), background 0.35s ease;
    animation: cardEnter 0.72s var(--ease-out) both;
  }
  .card[data-focused="true"] { box-shadow: var(--card-shadow-focus); }

  .card-tick {
    position: absolute;
    width: 6px;
    height: 6px;
    border-color: var(--tick-color);
    border-style: solid;
    border-width: 0;
    pointer-events: none;
    z-index: 3;
    opacity: 0.65;
  }
  .card-tick.tl { top: 14px; left: 14px; border-top-width: 1px; border-left-width: 1px; }
  .card-tick.tr { top: 14px; right: 14px; border-top-width: 1px; border-right-width: 1px; }
  .card-tick.bl { bottom: 14px; left: 14px; border-bottom-width: 1px; border-left-width: 1px; }
  .card-tick.br { bottom: 14px; right: 14px; border-bottom-width: 1px; border-right-width: 1px; }

  .card-glare {
    position: absolute;
    inset: 0;
    border-radius: inherit;
    pointer-events: none;
    z-index: 0;
    opacity: var(--spot-op);
    background: radial-gradient(360px circle at var(--mx) var(--my), var(--card-glare) 0%, transparent 64%);
    transition: opacity 0.35s ease;
  }
  .card-bezel {
    position: absolute;
    inset: 0;
    border-radius: inherit;
    padding: 1px;
    background: var(--card-bezel-base);
    -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
    -webkit-mask-composite: xor;
    mask: linear-gradient(#000 0 0) content-box exclude, linear-gradient(#000 0 0);
    pointer-events: none;
    z-index: 4;
  }
  .card-bezel-spot {
    position: absolute;
    inset: 0;
    border-radius: inherit;
    padding: 1px;
    background: radial-gradient(220px circle at var(--mx) var(--my), var(--card-bezel-spot) 0%, var(--card-bezel-spot-2) 38%, transparent 72%);
    -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
    -webkit-mask-composite: xor;
    mask: linear-gradient(#000 0 0) content-box exclude, linear-gradient(#000 0 0);
    opacity: var(--spot-op);
    pointer-events: none;
    z-index: 5;
    transition: opacity 0.3s ease;
  }
  .card-error-rim {
    position: absolute;
    inset: 0;
    border-radius: inherit;
    padding: 1px;
    background: linear-gradient(180deg, var(--danger-rim) 0%, transparent 50%, var(--danger-rim) 100%);
    -webkit-mask: linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0);
    -webkit-mask-composite: xor;
    mask: linear-gradient(#000 0 0) content-box exclude, linear-gradient(#000 0 0);
    opacity: 0;
    pointer-events: none;
    z-index: 6;
  }
  .card.error-flash .card-error-rim { animation: errorRimFlash 0.65s var(--ease-out) both; }
  @keyframes errorRimFlash {
    0% { opacity: 0; }
    20% { opacity: 1; }
    100% { opacity: 0; }
  }

  .card::before {
    content: "";
    position: absolute;
    top: 0;
    left: 28px;
    right: 28px;
    height: 1px;
    background: var(--card-rim-top);
    pointer-events: none;
    z-index: 4;
  }
  .card-rim-travel {
    position: absolute;
    top: 0;
    left: 0;
    width: 120px;
    height: 1px;
    background: var(--card-rim-travel);
    pointer-events: none;
    z-index: 5;
    transform: translateX(-140px);
    animation: rimTravel 7.4s cubic-bezier(0.4, 0, 0.2, 1) infinite;
  }
  @keyframes rimTravel {
    0%, 14% { transform: translateX(-140px); opacity: 0; }
    26% { opacity: 0.95; }
    64% { transform: translateX(460px); opacity: 0.1; }
    100% { transform: translateX(460px); opacity: 0; }
  }

  .card > section { position: relative; z-index: 2; }
  .card.shake { animation: subtleShake 0.4s cubic-bezier(0.36, 0.07, 0.19, 0.97) both; }

  .view-fade > * { animation: rise 0.56s var(--ease-out) both; }
  .view-fade > *:nth-child(1) { animation-delay: 0.02s; }
  .view-fade > *:nth-child(2) { animation-delay: 0.06s; }
  .view-fade > *:nth-child(3) { animation-delay: 0.10s; }
  .view-fade > *:nth-child(4) { animation-delay: 0.14s; }
  .view-fade > *:nth-child(5) { animation-delay: 0.18s; }
  .view-fade > *:nth-child(n+6) { animation-delay: 0.22s; }

  @keyframes cardEnter {
    from { opacity: 0; transform: translateY(18px) scale(0.975); filter: blur(6px); }
    to { opacity: 1; transform: none; filter: none; }
  }
  @keyframes rise {
    from { opacity: 0; transform: translateY(8px); }
    to { opacity: 1; transform: none; }
  }
  @keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
  @keyframes subtleShake {
    0%, 100% { transform: translateX(0); }
    20% { transform: translateX(-6px); }
    46% { transform: translateX(4.5px); }
    72% { transform: translateX(-2.5px); }
    88% { transform: translateX(1px); }
  }

  /* ==========================================================================
     6. Kinetic Brand Icon & Editorial Typography
     ========================================================================== */
  .brand-header {
    display: flex;
    flex-direction: column;
    align-items: center;
    text-align: center;
    margin-bottom: 24px;
  }
  .icon-halo {
    position: relative;
    width: 60px;
    height: 60px;
    margin-bottom: 22px;
    display: grid;
    place-items: center;
  }
  .icon-halo::before {
    content: "";
    position: absolute;
    inset: -14px;
    border-radius: 50%;
    border: 1px solid var(--halo-ring);
    pointer-events: none;
  }
  .icon-halo::after {
    content: "";
    position: absolute;
    inset: -32px;
    border-radius: 50%;
    background: var(--halo-glow);
    pointer-events: none;
    animation: auraBreath 6s ease-in-out infinite;
  }
  @keyframes auraBreath {
    0%, 100% { opacity: 0.72; transform: scale(0.96); }
    50% { opacity: 1; transform: scale(1.05); }
  }

  .icon-orbit {
    position: absolute;
    inset: -15px;
    width: 90px;
    height: 90px;
    pointer-events: none;
    animation: orbitSpin 12s linear infinite;
  }
  body.is-busy .icon-orbit {
    animation-duration: 1.35s;
  }
  @keyframes orbitSpin { to { transform: rotate(360deg); } }

  .app-icon-wrap {
    position: relative;
    z-index: 1;
    width: 60px;
    height: 60px;
    border-radius: 15px;
    overflow: hidden;
    transform: translate3d(var(--ix, 0px), var(--iy, 0px), 0);
    will-change: transform;
    box-shadow: var(--icon-pedestal);
  }
  .app-icon-wrap::after {
    content: "";
    position: absolute;
    inset: -20%;
    background: linear-gradient(125deg, transparent 32%, rgba(255, 255, 255, 0.44) 50%, transparent 68%);
    transform: translateX(-140%);
    pointer-events: none;
  }
  .app-icon-wrap.sheen-run::after { animation: tileSheen 0.88s var(--ease-out) forwards; }
  @media (hover: hover) and (pointer: fine) {
    .icon-halo:hover .app-icon-wrap::after { animation: tileSheen 0.85s var(--ease-out) forwards; }
  }
  @keyframes tileSheen {
    from { transform: translateX(-140%); }
    to { transform: translateX(140%); }
  }
  .app-icon { width: 60px; height: 60px; display: block; }

  .eyebrow {
    margin: 0 0 8px;
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--ink-4);
    transition: opacity 0.18s ease, transform 0.22s var(--ease-out), filter 0.18s ease;
  }
  h1 {
    margin: 0;
    font-family: var(--font-display);
    font-size: 26px;
    font-weight: 600;
    letter-spacing: -0.035em;
    line-height: 1.18;
    color: var(--ink);
    background: var(--title);
    -webkit-background-clip: text;
    background-clip: text;
    -webkit-text-fill-color: transparent;
    transition: opacity 0.18s ease, transform 0.22s var(--ease-out), filter 0.18s ease;
  }
  .state-desc {
    margin: 8px 0 0;
    font-size: 13.5px;
    color: var(--ink-3);
    line-height: 1.6;
    transition: opacity 0.18s ease, transform 0.22s var(--ease-out), filter 0.18s ease;
  }
  .morph-out {
    opacity: 0 !important;
    transform: translateY(-4px) !important;
    filter: blur(3px) !important;
  }

  /* ==========================================================================
     7. Segmented Mode Tabs
     ========================================================================== */
  .tabs {
    position: relative;
    display: grid;
    grid-template-columns: 1fr 1fr;
    padding: 3px;
    border-radius: 12px;
    background: var(--tab-track);
    border: 1px solid var(--tab-track-border);
    box-shadow: var(--tab-track-inset);
    margin-bottom: 20px;
  }
  .tab-indicator {
    position: absolute;
    top: 3px;
    bottom: 3px;
    left: 3px;
    width: calc(50% - 3px);
    border-radius: 9px;
    background: var(--tab-active);
    box-shadow: var(--tab-active-shadow);
    transform-origin: center center;
    transition: transform 0.4s var(--ease-spring);
    pointer-events: none;
  }
  .tabs[data-mode="register"] .tab-indicator { transform: translateX(100%); }
  .tabs.impulse .tab-indicator { animation: tabStretch 0.36s var(--ease-spring); }
  @keyframes tabStretch {
    0% { scale: 1 1; }
    40% { scale: 1.07 0.94; }
    100% { scale: 1 1; }
  }
  .tab {
    position: relative;
    z-index: 1;
    height: 34px;
    border: 0;
    background: transparent;
    color: var(--ink-3);
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 500;
    cursor: pointer;
    border-radius: 9px;
    transition: color 0.2s ease;
  }
  .tab:hover { color: var(--ink-2); }
  .tab.active { color: var(--ink); font-weight: 600; }

  /* ==========================================================================
     8. Input Fields, Valid Check & Strength Meter
     ========================================================================== */
  .field { position: relative; margin-bottom: 10px; }
  .field-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }

  .reg-collapse {
    display: grid;
    grid-template-rows: 0fr;
    opacity: 0;
    visibility: hidden;
    transition: grid-template-rows 0.36s var(--ease-out), opacity 0.18s ease, visibility 0.36s;
  }
  .reg-collapse.is-open {
    grid-template-rows: 1fr;
    opacity: 1;
    visibility: visible;
    transition: grid-template-rows 0.36s var(--ease-out), opacity 0.26s ease 0.05s, visibility 0s;
  }
  .reg-collapse-inner { overflow: hidden; padding: 4px; margin: -4px; }

  .field-icon {
    position: absolute;
    left: 15px;
    top: 50%;
    width: 16px;
    height: 16px;
    margin-top: -8px;
    color: var(--ink-4);
    pointer-events: none;
    transition: color 0.2s ease, transform 0.26s var(--ease-spring);
  }
  .field:focus-within .field-icon { color: var(--ink); transform: scale(1.06); }

  .field-valid {
    position: absolute;
    right: 14px;
    top: 50%;
    width: 14px;
    height: 14px;
    margin-top: -7px;
    color: var(--jade);
    opacity: 0;
    transform: scale(0.65);
    pointer-events: none;
    transition: opacity 0.22s ease, transform 0.3s var(--ease-spring);
  }
  .field-valid path { stroke-dasharray: 24; stroke-dashoffset: 24; transition: stroke-dashoffset 0.32s var(--ease-out); }
  .field.is-valid .field-valid { opacity: 0.95; transform: scale(1); }
  .field.is-valid .field-valid path { stroke-dashoffset: 0; }

  .field input {
    width: 100%;
    height: 54px;
    padding: 20px 36px 6px 44px;
    border-radius: 12px;
    border: 1px solid var(--field-border);
    background: var(--field-bg);
    box-shadow: var(--field-inset);
    color: var(--ink);
    font-family: inherit;
    font-size: 14.5px;
    letter-spacing: -0.005em;
    outline: none;
    transition: border-color 0.2s ease, background-color 0.2s ease, box-shadow 0.22s ease;
  }
  .field input.no-icon { padding-left: 15px; padding-right: 14px; }
  .field input.no-icon.has-valid { padding-right: 32px; }
  .field input.has-toggle { padding-right: 46px; }
  .field input::placeholder { color: transparent; }
  .field input:hover:not(:focus):not(:disabled) { background: var(--field-bg-hover); border-color: var(--field-border-hover); }
  .field input:focus {
    background: var(--field-bg-focus);
    border-color: var(--field-border-focus);
    box-shadow: var(--field-inset), var(--field-ring);
  }
  .field input:-webkit-autofill,
  .field input:-webkit-autofill:hover,
  .field input:-webkit-autofill:focus {
    -webkit-text-fill-color: var(--ink);
    caret-color: var(--ink);
    transition: background-color 9999s ease-out 0s;
  }

  .field label {
    position: absolute;
    left: 45px;
    top: 50%;
    transform: translateY(-50%);
    transform-origin: left center;
    font-size: 14px;
    color: var(--ink-3);
    pointer-events: none;
    white-space: nowrap;
    transition: top 0.24s var(--ease-out), transform 0.24s var(--ease-out), color 0.2s ease, letter-spacing 0.2s ease;
  }
  .field input.no-icon + label { left: 16px; }
  .field input:focus + label,
  .field input:not(:placeholder-shown) + label,
  .field input:-webkit-autofill + label {
    top: 17px;
    transform: translateY(-50%) scale(0.8);
    letter-spacing: 0.01em;
    color: var(--ink-3);
  }
  .field input:focus + label { color: var(--ink-2); }

  .pass-toggle {
    position: absolute;
    right: 8px;
    top: 50%;
    width: 34px;
    height: 34px;
    margin-top: -17px;
    border: 0;
    background: transparent;
    color: var(--ink-4);
    border-radius: 9px;
    display: grid;
    place-items: center;
    cursor: pointer;
    transition: color 0.18s ease, background-color 0.18s ease;
  }
  .pass-toggle:hover { color: var(--ink); background: var(--subtle); }
  .pass-toggle svg {
    position: absolute;
    width: 16px;
    height: 16px;
    transition: opacity 0.2s ease, transform 0.28s var(--ease-spring);
  }
  .pass-toggle .eye-open { opacity: 1; transform: scale(1); }
  .pass-toggle .eye-closed { opacity: 0; transform: scale(0.75); pointer-events: none; }
  .pass-toggle[aria-pressed="true"] .eye-open { opacity: 0; transform: scale(0.75); pointer-events: none; }
  .pass-toggle[aria-pressed="true"] .eye-closed { opacity: 1; transform: scale(1); }

  .strength-collapse {
    display: grid;
    grid-template-rows: 0fr;
    opacity: 0;
    transition: grid-template-rows 0.28s var(--ease-out), opacity 0.2s ease;
  }
  .strength-collapse.is-open { grid-template-rows: 1fr; opacity: 1; }
  .strength-inner { overflow: hidden; }
  .strength-wrap {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 2px 2px 10px;
  }
  .strength-bars {
    flex: 1;
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 4px;
  }
  .strength-bars i {
    display: block;
    height: 2px;
    border-radius: 999px;
    background: var(--hairline);
    transition: background-color 0.28s ease;
  }
  .strength-label {
    font-size: 11px;
    font-weight: 500;
    color: var(--ink-4);
    min-width: 24px;
    text-align: right;
    transition: color 0.25s ease;
  }
  .strength-wrap[data-level="1"] .strength-bars i:nth-child(1) { background: var(--str-1); }
  .strength-wrap[data-level="1"] .strength-label { color: var(--str-1); }
  .strength-wrap[data-level="2"] .strength-bars i:nth-child(-n+2) { background: var(--str-2); }
  .strength-wrap[data-level="2"] .strength-label { color: var(--str-2); }
  .strength-wrap[data-level="3"] .strength-bars i:nth-child(-n+3) { background: var(--str-3); }
  .strength-wrap[data-level="3"] .strength-label { color: var(--str-3); }
  .strength-wrap[data-level="4"] .strength-bars i:nth-child(-n+4) { background: var(--str-4); }
  .strength-wrap[data-level="4"] .strength-label { color: var(--str-4); }

  .caps-hint {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin: 0 2px 10px;
    padding: 3px 10px;
    border-radius: 999px;
    background: var(--subtle);
    border: 1px solid var(--hairline);
    font-size: 11.5px;
    color: var(--ink-2);
    animation: rise 0.22s var(--ease-out) both;
  }
  .caps-hint svg { width: 12px; height: 12px; }

  /* ==========================================================================
     9. Feedback & Buttons
     ========================================================================== */
  .msg {
    display: flex;
    gap: 8px;
    margin: 6px 0 4px;
    padding: 10px 12px;
    border-radius: 11px;
    font-size: 13px;
    line-height: 1.5;
    color: var(--danger);
    background: var(--danger-bg);
    border: 1px solid var(--danger-border);
    animation: rise 0.26s var(--ease-out) both;
  }
  .msg:empty { display: none; }

  .actions { margin-top: 18px; }

  .btn {
    position: relative;
    width: 100%;
    height: 48px;
    border-radius: 12px;
    font-family: inherit;
    font-size: 14.5px;
    font-weight: 600;
    letter-spacing: -0.005em;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    overflow: hidden;
    -webkit-tap-highlight-color: transparent;
    transition: background 0.2s ease, border-color 0.2s ease, color 0.2s ease, box-shadow 0.25s ease, transform 0.16s var(--ease-spring), opacity 0.18s ease;
  }
  .btn:active:not(:disabled) { transform: scale(0.982); }
  .btn:disabled { opacity: 0.72; cursor: not-allowed; }
  .btn:focus-visible,
  .tab:focus-visible,
  .pass-toggle:focus-visible,
  .theme-switch button:focus-visible,
  .preview-bar button:focus-visible {
    outline: 2px solid var(--ink);
    outline-offset: 2px;
  }

  .btn-primary {
    --bx: 50%;
    --by: 50%;
    border: 0;
    background: var(--btn-bg);
    color: var(--btn-ink);
    box-shadow: var(--btn-shadow);
  }
  .btn-primary::before {
    content: "";
    position: absolute;
    inset: 0;
    background: radial-gradient(125px circle at var(--bx) var(--by), var(--btn-spot) 0%, transparent 72%);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.24s ease;
  }
  .btn-primary::after {
    content: "";
    position: absolute;
    inset: 0;
    background: var(--btn-sheen);
    transform: translateX(-120%);
    pointer-events: none;
  }
  @media (hover: hover) and (pointer: fine) {
    .btn-primary:hover:not(:disabled)::before { opacity: 1; }
    .btn-primary:hover:not(:disabled) { box-shadow: var(--btn-shadow-hover); transform: translateY(-1px); }
    .btn-primary:hover:not(:disabled)::after { transform: translateX(120%); transition: transform 0.85s var(--ease-out); }
    .btn-primary:hover:not(:disabled) .arrow { transform: translateX(3px); }
  }
  .btn-primary .arrow { width: 15px; height: 15px; transition: transform 0.25s var(--ease-spring); }
  .btn .btn-check { width: 16px; height: 16px; display: none; }
  .btn.loading .arrow { display: none; }
  .btn.loading::after { animation: btnShimmer 1.3s ease-in-out infinite; }
  .btn.is-confirmed .spinner,
  .btn.is-confirmed .arrow { display: none; }
  .btn.is-confirmed .btn-check { display: inline-block; }
  @keyframes btnShimmer {
    0% { transform: translateX(-120%); }
    100% { transform: translateX(120%); }
  }

  .btn-secondary {
    margin-top: 10px;
    border: 1px solid var(--btn2-border);
    background: var(--btn2-bg);
    color: var(--btn2-ink);
    font-weight: 500;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  .btn-secondary:hover:not(:disabled) { background: var(--btn2-bg-hover); border-color: var(--field-border-hover); }

  .btn-link {
    margin-top: 8px;
    height: 34px;
    border: 0;
    background: transparent;
    color: var(--ink-3);
    font-size: 13px;
    font-weight: 500;
  }
  .btn-link:hover:not(:disabled) { color: var(--ink); }

  .spinner {
    width: 15px;
    height: 15px;
    border: 1.75px solid currentColor;
    border-right-color: transparent;
    border-left-color: transparent;
    border-radius: 50%;
    animation: spin 0.72s linear infinite;
    display: none;
  }
  .btn.loading .spinner { display: inline-block; }
  @keyframes spin { to { transform: rotate(360deg); } }

  .scope-note {
    display: flex;
    gap: 9px;
    margin: 18px 0 0;
    padding-top: 16px;
    border-top: 1px solid var(--hairline);
    font-size: 12px;
    line-height: 1.6;
    color: var(--ink-3);
  }
  .scope-note svg { flex-shrink: 0; width: 14px; height: 14px; margin-top: 2px; color: var(--ink-4); }

  /* ==========================================================================
     10. Consent, Done & Invalid State Views
     ========================================================================== */
  .user-box {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 12px 14px;
    border-radius: 14px;
    border: 1px solid var(--field-border);
    background: var(--field-bg);
    box-shadow: var(--field-inset);
    margin-bottom: 18px;
  }
  .avatar {
    width: 42px;
    height: 42px;
    border-radius: 50%;
    background: var(--avatar-bg);
    color: var(--avatar-ink);
    display: grid;
    place-items: center;
    font-weight: 600;
    font-size: 15px;
    flex-shrink: 0;
    overflow: hidden;
    box-shadow: 0 0 0 1px var(--hairline), 0 4px 12px -4px rgba(0, 0, 0, 0.35);
  }
  .avatar img { width: 100%; height: 100%; object-fit: cover; }
  .user-meta { min-width: 0; flex: 1; }
  .user-name, .user-sub { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .user-name { font-size: 14.5px; font-weight: 600; color: var(--ink); }
  .user-sub { font-size: 12.5px; color: var(--ink-3); margin-top: 2px; }
  .user-badge {
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 500;
    color: var(--ink-2);
    background: var(--subtle);
    border: 1px solid var(--hairline);
  }
  .user-badge i {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: var(--jade);
    box-shadow: 0 0 0 3px var(--jade-soft);
    animation: jadePulse 2.4s ease-in-out infinite;
  }

  .state-view { text-align: center; padding: 14px 4px 10px; }
  .state-icon {
    position: relative;
    width: 64px;
    height: 64px;
    margin: 0 auto 22px;
    border-radius: 50%;
    display: grid;
    place-items: center;
    color: var(--ok);
    background: var(--subtle);
    border: 1px solid var(--hairline);
  }
  .state-icon::before,
  .state-icon::after {
    content: "";
    position: absolute;
    border-radius: 50%;
    border: 1px solid var(--halo-ring);
    pointer-events: none;
  }
  .state-icon::before { inset: -10px; animation: ringOut 1.1s var(--ease-out) 0.12s both; }
  .state-icon::after { inset: -22px; opacity: 0.55; animation: ringOut 1.4s var(--ease-out) 0.24s both; }
  .state-icon.is-danger {
    color: var(--danger);
    background: var(--danger-bg);
    border-color: var(--danger-border);
  }
  .state-icon.is-danger::before,
  .state-icon.is-danger::after { border-color: var(--danger-border); }
  .state-icon svg { width: 26px; height: 26px; }
  .state-icon .draw-circle { stroke-dasharray: 66; stroke-dashoffset: 66; animation: draw 0.55s var(--ease-out) 0.08s forwards; }
  .state-icon .draw { stroke-dasharray: 30; stroke-dashoffset: 30; animation: draw 0.52s var(--ease-out) 0.26s forwards; }
  @keyframes draw { to { stroke-dashoffset: 0; } }
  @keyframes ringOut { from { opacity: 0; transform: scale(0.75); } to { opacity: 1; transform: none; } }

  /* ==========================================================================
     11. Footer & Preview Inspector Pill
     ========================================================================== */
  .foot {
    position: relative;
    z-index: 2;
    margin-top: 26px;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 11.5px;
    letter-spacing: 0.02em;
    color: var(--ink-4);
    animation: fadeIn 0.8s var(--ease-out) 0.28s both;
  }
  .foot svg { width: 12px; height: 12px; }
  .foot-jade {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: var(--jade);
    box-shadow: 0 0 0 3px var(--jade-soft);
    animation: jadePulse 2.6s ease-in-out infinite;
  }
  @keyframes jadePulse {
    0%, 100% { opacity: 0.72; box-shadow: 0 0 0 2px var(--jade-soft); }
    50% { opacity: 1; box-shadow: 0 0 0 4.5px transparent; }
  }
  .foot .dot { width: 3px; height: 3px; border-radius: 50%; background: currentColor; opacity: 0.55; }

  .preview-bar {
    position: fixed;
    right: 20px;
    bottom: 18px;
    z-index: 40;
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding: 4px;
    border-radius: 999px;
    background: var(--chip-bg);
    border: 1px solid var(--chip-border);
    -webkit-backdrop-filter: blur(22px);
    backdrop-filter: blur(22px);
    box-shadow: 0 8px 24px -8px rgba(15, 23, 42, 0.20);
    animation: fadeIn 0.6s var(--ease-out) 0.35s both;
  }
  .preview-bar button {
    border: 0;
    background: transparent;
    color: var(--ink-3);
    font-family: inherit;
    font-size: 11px;
    font-weight: 500;
    padding: 5px 10px;
    border-radius: 999px;
    cursor: pointer;
    white-space: nowrap;
    transition: background-color 0.2s ease, color 0.2s ease;
  }
  .preview-bar button:hover { color: var(--ink); background: var(--subtle); }
  .preview-bar button.active {
    color: var(--ink);
    background: var(--chip-thumb);
    box-shadow: var(--chip-thumb-shadow);
  }

  .hidden { display: none !important; }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }

  ::view-transition-old(root),
  ::view-transition-new(root) { animation: none; mix-blend-mode: normal; }

  @media (max-width: 480px) {
    body { padding: 76px 14px 74px; }
    .topbar { padding: 16px 18px; }
    .wordmark-divider, .wordmark small { display: none; }
    .stage-tick { display: none; }
    .card { padding: 34px 22px 24px; border-radius: 22px; }
    .field-row { grid-template-columns: 1fr; gap: 0; }
    .preview-bar {
      right: 50%;
      transform: translateX(50%);
      bottom: 12px;
      max-width: calc(100vw - 24px);
      overflow-x: auto;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      animation-delay: 0s !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.01ms !important;
    }
  }
</style>
</head>
<body>
  <!-- Exact CodePulse SVG Definitions & Isometric Cube Artwork -->
  <svg width="0" height="0" style="position:absolute;pointer-events:none;overflow:hidden" aria-hidden="true">
    <defs>
      <linearGradient id="cp-tile-bg" x1="14%" y1="4%" x2="86%" y2="96%">
        <stop offset="0%" stop-color="#353946" />
        <stop offset="32%" stop-color="#1C1F27" />
        <stop offset="74%" stop-color="#0D0F14" />
        <stop offset="100%" stop-color="#06070A" />
      </linearGradient>
      <radialGradient id="cp-tile-glow" cx="28%" cy="18%" r="68%">
        <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.16" />
        <stop offset="48%" stop-color="#FFFFFF" stop-opacity="0.03" />
        <stop offset="100%" stop-color="#000000" stop-opacity="0" />
      </radialGradient>
      <linearGradient id="cp-tile-rim" x1="18%" y1="0%" x2="82%" y2="100%">
        <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.44" />
        <stop offset="32%" stop-color="#FFFFFF" stop-opacity="0.12" />
        <stop offset="100%" stop-color="#FFFFFF" stop-opacity="0.04" />
      </linearGradient>
      <linearGradient id="cp-cube-top" x1="14%" y1="22%" x2="88%" y2="42%">
        <stop offset="0%" stop-color="#FFFFFF" />
        <stop offset="46%" stop-color="#F2F4F8" />
        <stop offset="80%" stop-color="#B9C0CE" />
        <stop offset="100%" stop-color="#707788" />
      </linearGradient>
      <linearGradient id="cp-cube-left" x1="16%" y1="24%" x2="54%" y2="94%">
        <stop offset="0%" stop-color="#F0F2F6" />
        <stop offset="34%" stop-color="#C8CDD8" />
        <stop offset="70%" stop-color="#585E6E" />
        <stop offset="100%" stop-color="#181B22" />
      </linearGradient>
      <radialGradient id="cp-cube-cavity" cx="62%" cy="68%" r="58%">
        <stop offset="0%" stop-color="#404554" />
        <stop offset="50%" stop-color="#191C24" />
        <stop offset="100%" stop-color="#050609" />
      </radialGradient>
      <linearGradient id="cp-cube-right" x1="92%" y1="42%" x2="42%" y2="92%">
        <stop offset="0%" stop-color="#949AA9" />
        <stop offset="38%" stop-color="#4B505E" />
        <stop offset="74%" stop-color="#1B1E26" />
        <stop offset="100%" stop-color="#090A0E" />
      </linearGradient>
      <linearGradient id="cp-cube-bevel" x1="50%" y1="62%" x2="86%" y2="41%" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#5A6070" />
        <stop offset="54%" stop-color="#CBD0DC" />
        <stop offset="100%" stop-color="#FFFFFF" />
      </linearGradient>
      <linearGradient id="cp-cube-sheen" x1="50%" y1="44%" x2="86%" y2="74%" gradientUnits="userSpaceOnUse">
        <stop offset="0%" stop-color="#FFFFFF" stop-opacity="0.2" />
        <stop offset="60%" stop-color="#FFFFFF" stop-opacity="0.045" />
        <stop offset="100%" stop-color="#FFFFFF" stop-opacity="0" />
      </linearGradient>
      <linearGradient id="cp-orbit-grad" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="var(--orbit-a)" />
        <stop offset="100%" stop-color="var(--orbit-b)" />
      </linearGradient>
      <clipPath id="cp-clip-right">
        <path d="M 50 62.6 L 84.3 42.8 Q 86.4 41.6 86.4 43.9 L 86.4 65.2 Q 86.4 71 81.4 73.9 L 51.0 91.5 Q 50 92.1 50 91.2 Z" />
      </clipPath>
      <symbol id="cp-app-icon" viewBox="0 0 120 120">
        <rect x="0.75" y="0.75" width="118.5" height="118.5" rx="29" fill="url(#cp-tile-bg)" />
        <rect x="0.75" y="0.75" width="118.5" height="118.5" rx="29" fill="url(#cp-tile-glow)" />
        <rect x="0.75" y="0.75" width="118.5" height="118.5" rx="29" fill="none" stroke="url(#cp-tile-rim)" stroke-width="1.5" />
        <g transform="translate(21.6, 21.6) scale(0.768)">
          <path d="M 50 49.8 L 85.8 29.2 L 85.8 43.2 L 50 63.8 Z" fill="url(#cp-cube-cavity)" />
          <path d="M 14.2 29.4 L 50 50.1 L 50 91.6 Q 50 92.2 49.0 91.6 L 18.6 73.9 Q 13.6 71 13.6 65.2 L 13.6 30.8 Q 13.6 29.2 14.2 29.4 Z" fill="url(#cp-cube-left)" />
          <path d="M 14.8 28.3 L 45.8 10.4 Q 50 8 54.2 10.4 L 85.4 28.4 Q 86.8 29.2 85.4 30.0 L 50 50.4 L 14.4 29.9 Q 13.4 29.2 14.8 28.3 Z" fill="url(#cp-cube-top)" />
          <path d="M 50 62.6 L 84.3 42.8 Q 86.4 41.6 86.4 43.9 L 86.4 65.2 Q 86.4 71 81.4 73.9 L 51.0 91.5 Q 50 92.1 50 91.2 Z" fill="url(#cp-cube-right)" />
          <ellipse cx="69" cy="52" rx="22" ry="15" fill="url(#cp-cube-sheen)" clip-path="url(#cp-clip-right)" />
          <path d="M 50.6 62.25 L 84.4 42.75 Q 85.9 41.9 86.1 43.5" fill="none" stroke="url(#cp-cube-bevel)" stroke-width="1.65" stroke-linecap="round" />
          <path d="M 14.8 29.5 L 50 50.1" fill="none" stroke="rgba(255,255,255,0.65)" stroke-width="0.9" stroke-linecap="round" />
        </g>
      </symbol>
    </defs>
  </svg>

  <!-- Seamless Open-Space Infinity Studio Stage (Zero Horizon / Half-Arc) -->
  <div class="bg-stage" aria-hidden="true">
    <div class="bg-cyclorama"></div>
    <div class="bg-caustics">
      <div class="caustic caustic-1"></div>
      <div class="caustic caustic-2"></div>
    </div>
    <canvas id="bg-canvas"></canvas>
    <div class="bg-grain"></div>
    <div class="bg-vignette"></div>
  </div>

  <!-- Discreet Architectural Registration Marks -->
  <div class="stage-tick tl" aria-hidden="true"></div>
  <div class="stage-tick tr" aria-hidden="true"></div>
  <div class="stage-tick bl" aria-hidden="true"></div>
  <div class="stage-tick br" aria-hidden="true"></div>

  <header class="topbar">
    <div class="wordmark">
      <div class="wordmark-icon">
        <svg viewBox="0 0 120 120" aria-hidden="true"><use href="#cp-app-icon" /></svg>
      </div>
      <span>CodePulse</span>
      <span class="wordmark-divider" aria-hidden="true"></span>
      <small>ACCOUNT</small>
    </div>
    <div class="theme-switch" role="group" aria-label="外观">
      <button type="button" data-theme-set="light" aria-pressed="false" title="浅色" aria-label="浅色模式">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" /></svg>
      </button>
      <button type="button" data-theme-set="dark" aria-pressed="true" title="深色" aria-label="深色模式">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" /></svg>
      </button>
    </div>
  </header>

  <main class="card" id="auth-card">
    <div class="card-tick tl" aria-hidden="true"></div>
    <div class="card-tick tr" aria-hidden="true"></div>
    <div class="card-tick bl" aria-hidden="true"></div>
    <div class="card-tick br" aria-hidden="true"></div>
    <div class="card-glare" aria-hidden="true"></div>
    <div class="card-bezel" aria-hidden="true"></div>
    <div class="card-bezel-spot" aria-hidden="true"></div>
    <div class="card-error-rim" aria-hidden="true"></div>
    <div class="card-rim-travel" aria-hidden="true"></div>

    <!-- 1. Invalid Ticket -->
    <section id="view-invalid" class="state-view hidden">
      <div class="state-icon is-danger" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <circle class="draw-circle" cx="12" cy="12" r="9.5" opacity="0.55" />
          <path class="draw" d="M12 7.5v5.5" />
          <path d="M12 16.2h.01" />
        </svg>
      </div>
      <h1>授权已失效</h1>
      <p class="state-desc" id="invalid-text">请返回桌面端重新登录。</p>
    </section>

    <!-- 2. Quick Consent -->
    <section id="view-consent" class="hidden">
      <div class="brand-header">
        <div class="icon-halo">
          <svg class="icon-orbit" viewBox="0 0 90 90" aria-hidden="true"><circle cx="45" cy="45" r="44" fill="none" stroke="url(#cp-orbit-grad)" stroke-width="1.15" stroke-linecap="round" stroke-dasharray="68 215" /></svg>
          <div class="app-icon-wrap sheen-run"><svg class="app-icon" viewBox="0 0 120 120" aria-hidden="true"><use href="#cp-app-icon" /></svg></div>
        </div>
        <p class="eyebrow">AUTHORIZE</p>
        <h1>确认登录</h1>
        <p class="state-desc">使用以下账号授权 CodePulse 桌面端</p>
      </div>
      <div class="user-box">
        <div class="avatar" id="consent-avatar"></div>
        <div class="user-meta">
          <div class="user-name" id="consent-name"></div>
          <div class="user-sub" id="consent-sub"></div>
        </div>
        <span class="user-badge"><i></i>已登录</span>
      </div>
      <div class="msg" id="consent-msg" role="alert"></div>
      <div>
        <button class="btn btn-primary" type="button" id="btn-approve">
          <span class="spinner" aria-hidden="true"></span>
          <span class="btn-label">继续登录并授权</span>
          <svg class="btn-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12" /></svg>
          <svg class="arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
        </button>
        <button class="btn btn-secondary" type="button" id="btn-switch-account">切换账号</button>
        <button class="btn btn-link" type="button" data-deny>取消</button>
      </div>
    </section>

    <!-- 3. Login / Register -->
    <section id="view-auth" class="hidden">
      <div class="brand-header">
        <div class="icon-halo">
          <svg class="icon-orbit" viewBox="0 0 90 90" aria-hidden="true"><circle cx="45" cy="45" r="44" fill="none" stroke="url(#cp-orbit-grad)" stroke-width="1.15" stroke-linecap="round" stroke-dasharray="68 215" /></svg>
          <div class="app-icon-wrap sheen-run" id="auth-icon-wrap"><svg class="app-icon" viewBox="0 0 120 120" aria-hidden="true"><use href="#cp-app-icon" /></svg></div>
        </div>
        <p class="eyebrow" id="auth-eyebrow">CODEPULSE ID</p>
        <h1 id="auth-title">欢迎回来</h1>
        <p class="state-desc" id="auth-subtitle">登录以授权 CodePulse 桌面端</p>
      </div>

      <div class="tabs" id="auth-tabs" data-mode="login" role="tablist" aria-label="登录或注册">
        <div class="tab-indicator" aria-hidden="true"></div>
        <button class="tab active" type="button" role="tab" aria-selected="true" data-mode="login">登录</button>
        <button class="tab" type="button" role="tab" aria-selected="false" data-mode="register">注册</button>
      </div>

      <form id="auth-form" novalidate>
        <div class="field" id="field-user">
          <svg class="field-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" /><circle cx="12" cy="7" r="4" /></svg>
          <input id="f-user" type="text" autocomplete="username" autocapitalize="off" spellcheck="false" placeholder=" " required>
          <label for="f-user" id="l-user">用户名或邮箱</label>
          <svg class="field-valid" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5" /></svg>
        </div>

        <div class="reg-collapse" id="wrap-reg-extra" aria-hidden="true">
          <div class="reg-collapse-inner">
            <div class="field-row">
              <div class="field">
                <input id="f-nick" class="no-icon" type="text" autocomplete="nickname" maxlength="40" placeholder=" " disabled>
                <label for="f-nick">昵称（可选）</label>
              </div>
              <div class="field" id="field-email">
                <input id="f-email" class="no-icon has-valid" type="email" autocomplete="email" placeholder=" " disabled>
                <label for="f-email">邮箱（可选）</label>
                <svg class="field-valid" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5" /></svg>
              </div>
            </div>
          </div>
        </div>

        <div class="field">
          <svg class="field-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="11" width="17" height="10" rx="2.5" /><path d="M7.5 11V7.5a4.5 4.5 0 0 1 9 0V11" /></svg>
          <input id="f-pass" class="has-toggle" type="password" autocomplete="current-password" minlength="6" placeholder=" " required>
          <label for="f-pass" id="l-pass">密码</label>
          <button class="pass-toggle" type="button" id="btn-toggle-pass" aria-label="显示密码" aria-pressed="false">
            <svg class="eye-open" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" /><circle cx="12" cy="12" r="3" /></svg>
            <svg class="eye-closed" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24" /><line x1="1" y1="1" x2="23" y2="23" /></svg>
          </button>
        </div>

        <div class="strength-collapse" id="strength-collapse" aria-hidden="true">
          <div class="strength-inner">
            <div class="strength-wrap" id="strength-wrap" data-level="0">
              <div class="strength-bars"><i></i><i></i><i></i><i></i></div>
              <span class="strength-label" id="strength-label"></span>
            </div>
          </div>
        </div>

        <div class="caps-hint hidden" id="caps-hint">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4 4 12h4.5v4h7v-4H20z" /><path d="M8.5 20h7" /></svg>
          大写锁定已开启
        </div>

        <div class="msg" id="auth-msg" role="alert"></div>

        <div class="actions">
          <button class="btn btn-primary" type="submit" id="btn-submit">
            <span class="spinner" aria-hidden="true"></span>
            <span id="btn-submit-text">登录并授权</span>
            <svg class="btn-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12" /></svg>
            <svg class="arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
          </button>
          <button class="btn btn-link" type="button" data-deny>取消</button>
        </div>
      </form>

      <p class="scope-note">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.4 7.5 9.5 4.3-1.1 7.5-4.9 7.5-9.5V6z" /></svg>
        <span id="account-scope"></span>
      </p>
    </section>

    <!-- 4. Done -->
    <section id="view-done" class="state-view hidden">
      <div class="state-icon" id="done-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
          <circle class="draw-circle" cx="12" cy="12" r="9.5" opacity="0.35" />
          <polyline class="draw" points="8.5 12.2 11 14.7 15.8 9.6" />
        </svg>
      </div>
      <h1 id="done-title">已完成授权</h1>
      <p class="state-desc" id="done-text">请返回 CodePulse</p>
    </section>
  </main>

  <footer class="foot">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2.5" /><path d="M8 11V7.5a4 4 0 0 1 8 0V11" /></svg>
    <span class="foot-jade" aria-hidden="true"></span>
    <span id="foot-conn">安全连接</span>
    <span class="dot" aria-hidden="true"></span>
    <span>CodePulse</span>
  </footer>

  <script>
    /* ========================================================================
       1. Bulletproof Dual-Theme Management + MutationObserver Canvas Sync
       ======================================================================== */
    const THEME_KEY = "cp-auth-theme";
    const root = document.documentElement;
    const metaTheme = document.getElementById("meta-theme-color");

    function getTheme() {
      return root.getAttribute("data-theme") === "light" ? "light" : "dark";
    }

    function syncThemeButtons() {
      const current = getTheme();
      document.querySelectorAll("[data-theme-set]").forEach(btn => {
        btn.setAttribute("aria-pressed", String(btn.dataset.themeSet === current));
      });
      if (metaTheme) metaTheme.setAttribute("content", current === "light" ? "#F2F4F8" : "#050507");
    }

    function applyTheme(next, origin) {
      if (next !== "light" && next !== "dark") return;
      const commit = () => {
        root.setAttribute("data-theme", next);
        syncThemeButtons();
        if (typeof window.__cpSetCanvasTheme === "function") window.__cpSetCanvasTheme(next);
      };
      try { localStorage.setItem(THEME_KEY, next); } catch (_) {}

      const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (!document.startViewTransition || reduce || !origin) {
        commit();
        return;
      }
      try {
        const rect = origin.getBoundingClientRect();
        const x = rect.left + rect.width / 2;
        const y = rect.top + rect.height / 2;
        const r = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
        const transition = document.startViewTransition(commit);
        if (transition && transition.ready) {
          transition.ready.then(() => {
            root.animate(
              { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${r}px at ${x}px ${y}px)`] },
              { duration: 600, easing: "cubic-bezier(0.22, 1, 0.36, 1)", pseudoElement: "::view-transition-new(root)" }
            );
          }).catch(() => {});
        }
      } catch (_) {
        commit();
      }
    }

    document.querySelectorAll("[data-theme-set]").forEach(btn => {
      btn.addEventListener("click", () => applyTheme(btn.dataset.themeSet, btn));
    });
    syncThemeButtons();

    /* ========================================================================
       2. High-DPI Interactive Drafting Canvas (Live Theme-Aware)
       ======================================================================== */
    (function initCanvas() {
      const canvas = document.getElementById("bg-canvas");
      if (!canvas) return;
      const ctx = canvas.getContext("2d");
      const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;

      const PALETTE = {
        dark: {
          grid: "rgba(255, 255, 255, 0.045)",
          crossRgb: "255, 255, 255",
          crossBase: 0.16,
          crossLit: 0.52,
          lensInner: "rgba(220, 230, 255, 0.10)",
          lensOuter: "rgba(220, 230, 255, 0)",
          moteRgb: "235, 240, 255",
          moteScale: 0.85,
          burstRing: "rgba(255, 255, 255, ",
          sparkA: "rgba(248, 250, 255, ",
          sparkB: "rgba(200, 212, 240, ",
        },
        light: {
          grid: "rgba(15, 23, 42, 0.055)",
          crossRgb: "15, 23, 42",
          crossBase: 0.18,
          crossLit: 0.48,
          lensInner: "rgba(255, 255, 255, 0.58)",
          lensOuter: "rgba(255, 255, 255, 0)",
          moteRgb: "30, 41, 59",
          moteScale: 0.45,
          burstRing: "rgba(15, 23, 42, ",
          sparkA: "rgba(15, 23, 42, ",
          sparkB: "rgba(100, 116, 139, ",
        },
      };

      let currentTheme = getTheme();
      let w = 0, h = 0, dpr = 1, rafId = 0;
      const GRID = 68;
      const pointer = { x: innerWidth * 0.5, y: innerHeight * 0.42, tx: innerWidth * 0.5, ty: innerHeight * 0.42 };
      const particles = [];
      const ripples = [];
      const sparks = [];
      const burstRings = [];

      window.__cpSetCanvasTheme = function (next) {
        currentTheme = next === "light" ? "light" : "dark";
        if (reduce) draw(0);
      };

      new MutationObserver(() => {
        const t = getTheme();
        if (t !== currentTheme) {
          currentTheme = t;
          if (reduce) draw(0);
        }
      }).observe(root, { attributes: true, attributeFilter: ["data-theme"] });

      function resize() {
        dpr = Math.min(window.devicePixelRatio || 1, 2);
        w = window.innerWidth;
        h = window.innerHeight;
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        canvas.style.width = w + "px";
        canvas.style.height = h + "px";
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      }

      function seedParticles() {
        particles.length = 0;
        const count = 40;
        for (let i = 0; i < count; i++) {
          const depth = 0.3 + Math.random() * 0.7;
          particles.push({
            x: Math.random() * w,
            y: Math.random() * h,
            r: 0.7 + depth * 1.15,
            vx: (Math.random() - 0.5) * 0.14,
            vy: -(0.09 + depth * 0.2),
            depth,
            phase: Math.random() * Math.PI * 2,
            alpha: 0.2 + Math.random() * 0.34,
          });
        }
      }

      window.triggerSuccessBurst = function (ox, oy) {
        if (reduce) return;
        const cx = typeof ox === "number" ? ox : w * 0.5;
        const cy = typeof oy === "number" ? oy : h * 0.46;
        burstRings.push({ x: cx, y: cy, r: 24, maxR: 250, life: 1 });
        burstRings.push({ x: cx, y: cy, r: 10, maxR: 185, life: 1, delay: 0.12 });
        const count = 28;
        for (let i = 0; i < count; i++) {
          const ang = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.14;
          const spd = 2.0 + Math.random() * 4.2;
          sparks.push({
            x: cx,
            y: cy,
            vx: Math.cos(ang) * spd,
            vy: Math.sin(ang) * spd,
            len: 5 + Math.random() * 7,
            life: 1,
            decay: 0.015 + Math.random() * 0.012,
            alt: i % 3 === 0,
          });
        }
      };

      function draw(time) {
        if (document.hidden && !reduce) {
          rafId = requestAnimationFrame(draw);
          return;
        }
        ctx.clearRect(0, 0, w, h);

        pointer.x += (pointer.tx - pointer.x) * 0.09;
        pointer.y += (pointer.ty - pointer.y) * 0.09;

        const isLight = getTheme() === "light";
        const p = PALETTE[isLight ? "light" : "dark"];

        // Cursor illumination lens
        const lens = ctx.createRadialGradient(pointer.x, pointer.y, 0, pointer.x, pointer.y, 240);
        lens.addColorStop(0, p.lensInner);
        lens.addColorStop(1, p.lensOuter);
        ctx.fillStyle = lens;
        ctx.beginPath();
        ctx.arc(pointer.x, pointer.y, 240, 0, Math.PI * 2);
        ctx.fill();

        // Architectural drafting grid lines
        const ox = (w % GRID) * 0.5;
        const oy = (h % GRID) * 0.5;
        const cols = Math.ceil(w / GRID) + 1;
        const rows = Math.ceil(h / GRID) + 1;

        ctx.lineWidth = 1;
        ctx.strokeStyle = p.grid;
        ctx.beginPath();
        for (let c = 0; c <= cols; c++) {
          const x = Math.round(ox + c * GRID) + 0.5;
          ctx.moveTo(x, 0);
          ctx.lineTo(x, h);
        }
        for (let r = 0; r <= rows; r++) {
          const y = Math.round(oy + r * GRID) + 0.5;
          ctx.moveTo(0, y);
          ctx.lineTo(w, y);
        }
        ctx.stroke();

        // '+' intersection crosshairs illuminated near cursor
        const cx = w * 0.5;
        const cy = h * 0.48;
        const maxDist = Math.hypot(w * 0.62, h * 0.62);
        const radius = 225;
        const tick = 3.5;

        for (let c = 0; c <= cols; c++) {
          const x = ox + c * GRID;
          for (let r = 0; r <= rows; r++) {
            const y = oy + r * GRID;
            const centerFade = Math.max(0, 1 - Math.hypot(x - cx, y - cy) / maxDist);
            const dist = Math.hypot(x - pointer.x, y - pointer.y);
            const prox = Math.max(0, 1 - dist / radius);

            const baseOp = p.crossBase * (0.22 + centerFade * 0.78);
            const litOp = prox * prox * p.crossLit;
            const totalOp = Math.min(0.62, baseOp + litOp);
            if (totalOp < 0.03) continue;

            ctx.strokeStyle = `rgba(${p.crossRgb}, ${totalOp.toFixed(3)})`;
            ctx.beginPath();
            ctx.moveTo(x - tick, y);
            ctx.lineTo(x + tick, y);
            ctx.moveTo(x, y - tick);
            ctx.lineTo(x, y + tick);
            ctx.stroke();
          }
        }

        // Subtle drifting depth motes
        const px = (pointer.x - w * 0.5) * 0.025;
        const py = (pointer.y - h * 0.5) * 0.019;
        const t = time * 0.001;
        for (let i = 0; i < particles.length; i++) {
          const m = particles[i];
          if (!reduce) {
            m.x += m.vx;
            m.y += m.vy;
            if (m.y < -12) { m.y = h + 12; m.x = Math.random() * w; }
            if (m.x < -12) m.x = w + 12;
            if (m.x > w + 12) m.x = -12;
          }
          const twinkle = 0.55 + 0.45 * Math.sin(t * 1.3 + m.phase);
          const op = m.alpha * twinkle * p.moteScale;
          ctx.fillStyle = `rgba(${p.moteRgb}, ${op.toFixed(3)})`;
          ctx.beginPath();
          ctx.arc(m.x - px * m.depth, m.y - py * m.depth, m.r, 0, Math.PI * 2);
          ctx.fill();
        }

        // Subtle click ripples
        for (let i = ripples.length - 1; i >= 0; i--) {
          const rp = ripples[i];
          rp.r += 2.6;
          rp.life -= 0.018;
          if (rp.life <= 0) { ripples.splice(i, 1); continue; }
          ctx.strokeStyle = `rgba(${p.crossRgb}, ${(rp.life * 0.18).toFixed(3)})`;
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Success burst rings
        for (let i = burstRings.length - 1; i >= 0; i--) {
          const br = burstRings[i];
          if (br.delay && br.delay > 0) { br.delay -= 0.016; continue; }
          br.r += (br.maxR - br.r) * 0.085;
          br.life -= 0.016;
          if (br.life <= 0) { burstRings.splice(i, 1); continue; }
          ctx.strokeStyle = `${p.burstRing}${(br.life * 0.25).toFixed(3)})`;
          ctx.lineWidth = 1.25;
          ctx.beginPath();
          ctx.arc(br.x, br.y, br.r, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Success burst sparks
        for (let i = sparks.length - 1; i >= 0; i--) {
          const s = sparks[i];
          const nx = s.x + s.vx;
          const ny = s.y + s.vy;
          s.vx *= 0.935;
          s.vy *= 0.935;
          s.life -= s.decay;
          if (s.life <= 0) { sparks.splice(i, 1); continue; }
          const ang = Math.atan2(s.vy, s.vx);
          const len = s.len * s.life;
          ctx.strokeStyle = `${s.alt ? p.sparkB : p.sparkA}${(s.life * 0.85).toFixed(3)})`;
          ctx.lineWidth = 1.3;
          ctx.lineCap = "round";
          ctx.beginPath();
          ctx.moveTo(s.x, s.y);
          ctx.lineTo(s.x + Math.cos(ang) * len, s.y + Math.sin(ang) * len);
          ctx.stroke();
          s.x = nx;
          s.y = ny;
        }

        if (!reduce) rafId = requestAnimationFrame(draw);
      }

      window.addEventListener("resize", () => { resize(); seedParticles(); if (reduce) draw(0); });
      window.addEventListener("pointermove", (e) => { pointer.tx = e.clientX; pointer.ty = e.clientY; }, { passive: true });
      window.addEventListener("pointerdown", (e) => {
        if (reduce || e.target.closest("#auth-card, .topbar, .preview-bar")) return;
        ripples.push({ x: e.clientX, y: e.clientY, r: 6, life: 1 });
      });

      resize();
      seedParticles();
      draw(0);
    })();

    /* ========================================================================
       3. Spotlight Bezel, Subtle Icon Parallax & Micro-Interactions
       ======================================================================== */
    const authCard = document.getElementById("auth-card");
    const btnApprove = document.getElementById("btn-approve");
    const btnSubmit = document.getElementById("btn-submit");

    (function initPointerEffects() {
      const canHover = window.matchMedia && matchMedia("(hover: hover) and (pointer: fine)").matches;
      const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (!canHover || reduce) return;

      let mx = 0, my = 0, tmx = 0, tmy = 0, active = false;
      let ix = 0, iy = 0, tix = 0, tiy = 0;

      function loop() {
        mx += (tmx - mx) * 0.14;
        my += (tmy - my) * 0.14;
        authCard.style.setProperty("--mx", mx.toFixed(1) + "px");
        authCard.style.setProperty("--my", my.toFixed(1) + "px");

        ix += (tix - ix) * 0.1;
        iy += (tiy - iy) * 0.1;
        document.querySelectorAll(".app-icon-wrap").forEach(el => {
          el.style.setProperty("--ix", ix.toFixed(2) + "px");
          el.style.setProperty("--iy", iy.toFixed(2) + "px");
        });
        requestAnimationFrame(loop);
      }

      window.addEventListener("pointermove", (e) => {
        const rect = authCard.getBoundingClientRect();
        tmx = e.clientX - rect.left;
        tmy = e.clientY - rect.top;

        tix = ((e.clientX / window.innerWidth) - 0.5) * 6;
        tiy = ((e.clientY / window.innerHeight) - 0.5) * 5;

        const near = e.clientX >= rect.left - 90 && e.clientX <= rect.right + 90 && e.clientY >= rect.top - 90 && e.clientY <= rect.bottom + 90;
        if (near && !active) { active = true; authCard.style.setProperty("--spot-op", "1"); }
        else if (!near && active) { active = false; authCard.style.setProperty("--spot-op", "0"); }
      }, { passive: true });

      [btnSubmit, btnApprove].forEach(btn => {
        if (!btn) return;
        btn.addEventListener("pointermove", (e) => {
          const r = btn.getBoundingClientRect();
          btn.style.setProperty("--bx", (e.clientX - r.left) + "px");
          btn.style.setProperty("--by", (e.clientY - r.top) + "px");
        });
      });

      requestAnimationFrame(loop);
    })();

    authCard.addEventListener("focusin", (e) => {
      if (e.target && e.target.tagName === "INPUT") authCard.setAttribute("data-focused", "true");
    });
    authCard.addEventListener("focusout", () => {
      setTimeout(() => {
        const act = document.activeElement;
        if (!authCard.contains(act) || act.tagName !== "INPUT") authCard.removeAttribute("data-focused");
      }, 0);
    });

    function triggerErrorShake() {
      authCard.classList.remove("shake", "error-flash");
      void authCard.offsetWidth;
      authCard.classList.add("shake", "error-flash");
    }

    function morphText(el, next) {
      if (!el || el.textContent === next) return;
      el.classList.add("morph-out");
      setTimeout(() => {
        el.textContent = next;
        el.classList.remove("morph-out");
      }, 150);
    }

    /* ========================================================================
       4. Context, View Management & Preserved Backend Contract
       ======================================================================== */
    const CTX = __CONTEXT_JSON__;
    const IS_PREVIEW = CTX.ticket === "demo" && (location.protocol === "file:" || location.protocol === "about:" || location.protocol === "blob:" || location.protocol === "data:" || !location.hostname || /googleusercontent\.com$/i.test(location.hostname));

    const views = {
      invalid: document.getElementById("view-invalid"),
      consent: document.getElementById("view-consent"),
      auth: document.getElementById("view-auth"),
      done: document.getElementById("view-done"),
    };

    let mode = "login";

    function show(name) {
      Object.entries(views).forEach(([k, el]) => {
        const active = k === name;
        el.classList.toggle("hidden", !active);
        el.classList.remove("view-fade");
        if (active) { void el.offsetWidth; el.classList.add("view-fade"); }
      });
      syncPreviewBar(name);
      if (name === "done") {
        setTimeout(() => {
          const icon = document.getElementById("done-icon");
          if (icon && window.triggerSuccessBurst) {
            const r = icon.getBoundingClientRect();
            window.triggerSuccessBurst(r.left + r.width / 2, r.top + r.height / 2);
          }
        }, 120);
      }
    }

    function setMsg(id, text) {
      const el = document.getElementById(id);
      if (!el) return;
      el.textContent = text || "";
      if (text) triggerErrorShake();
    }

    function setLoading(btn, loading) {
      document.body.classList.toggle("is-busy", loading);
      btn.setAttribute("aria-busy", String(loading));
      btn.classList.toggle("loading", loading);
      document.querySelectorAll("main button").forEach(el => { el.disabled = loading; });
    }

    async function post(url, data) {
      if (IS_PREVIEW) {
        await new Promise(resolve => setTimeout(resolve, 680));
        return {
          approved: true,
          account: {
            username: (data && data.username) || "developer",
            nickname: (data && (data.nickname || data.username)) || "Developer",
          },
        };
      }
      if (location.protocol === "file:") {
        throw new Error("这是本地预览，请从 CodePulse 桌面端发起登录。");
      }
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": CTX.csrf || "",
        },
        body: JSON.stringify(Object.assign({ ticket: CTX.ticket }, data || {})),
      });
      const json = await resp.json().catch(() => ({}));
      if (json.csrf) CTX.csrf = json.csrf;
      if (!resp.ok) throw new Error(json.error || "请求失败");
      return json;
    }

    function renderAvatar(el, account) {
      el.textContent = "";
      if (account && account.avatar_url) {
        const img = document.createElement("img");
        img.src = account.avatar_url;
        img.alt = "";
        el.appendChild(img);
      } else {
        const name = (account && (account.nickname || account.username)) || "U";
        el.textContent = name.slice(0, 1).toUpperCase();
      }
    }

    /* ========================================================================
       5. Mode Switching, Strength Meter, Valid Check & Caps Lock
       ======================================================================== */
    const tabsEl = document.getElementById("auth-tabs");
    const userInput = document.getElementById("f-user");
    const emailInput = document.getElementById("f-email");
    const passInput = document.getElementById("f-pass");
    const strengthCollapse = document.getElementById("strength-collapse");
    const strengthWrap = document.getElementById("strength-wrap");
    const strengthLabel = document.getElementById("strength-label");

    function updateStrength() {
      const v = passInput.value;
      if (!v || mode !== "register") {
        strengthWrap.setAttribute("data-level", "0");
        strengthLabel.textContent = "";
        return;
      }
      let score = 0;
      if (v.length >= 6) score++;
      if (v.length >= 10) score++;
      if (/[A-Z]/.test(v) && /[a-z]/.test(v)) score++;
      if (/\d/.test(v) || /[^A-Za-z0-9]/.test(v)) score++;
      score = Math.max(1, Math.min(4, score));
      const labels = ["", "弱", "一般", "良好", "强"];
      strengthWrap.setAttribute("data-level", String(score));
      strengthLabel.textContent = labels[score];
    }

    function setMode(next, silent) {
      const changed = mode !== next;
      mode = next;
      const isReg = mode === "register";
      tabsEl.setAttribute("data-mode", mode);
      if (changed && !silent) {
        tabsEl.classList.remove("impulse");
        void tabsEl.offsetWidth;
        tabsEl.classList.add("impulse");
        const iconWrap = document.getElementById("auth-icon-wrap");
        if (iconWrap) { iconWrap.classList.remove("sheen-run"); void iconWrap.offsetWidth; iconWrap.classList.add("sheen-run"); }
      }
      document.querySelectorAll(".tab").forEach(btn => {
        const active = btn.dataset.mode === mode;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", String(active));
      });

      const eb = isReg ? "CREATE ACCOUNT" : "CODEPULSE ID";
      const tt = isReg ? "创建账号" : "欢迎回来";
      const st = isReg ? "注册并授权 CodePulse 桌面端" : "登录以授权 CodePulse 桌面端";

      if (silent || !changed) {
        document.getElementById("auth-eyebrow").textContent = eb;
        document.getElementById("auth-title").textContent = tt;
        document.getElementById("auth-subtitle").textContent = st;
      } else {
        morphText(document.getElementById("auth-eyebrow"), eb);
        morphText(document.getElementById("auth-title"), tt);
        morphText(document.getElementById("auth-subtitle"), st);
      }

      document.getElementById("l-user").textContent = isReg ? "用户名" : "用户名或邮箱";
      const regWrap = document.getElementById("wrap-reg-extra");
      regWrap.classList.toggle("is-open", isReg);
      regWrap.setAttribute("aria-hidden", String(!isReg));
      document.getElementById("f-nick").disabled = !isReg;
      emailInput.disabled = !isReg;

      strengthCollapse.classList.toggle("is-open", isReg);
      strengthCollapse.setAttribute("aria-hidden", String(!isReg));
      updateStrength();

      passInput.autocomplete = isReg ? "new-password" : "current-password";
      document.getElementById("l-pass").textContent = isReg ? "设置密码（至少 6 位）" : "密码";
      document.getElementById("btn-submit-text").textContent = isReg ? "注册并授权" : "登录并授权";
      document.getElementById("auth-msg").textContent = "";
      syncPreviewBar("auth");
    }

    document.querySelectorAll(".tab").forEach(btn => {
      btn.addEventListener("click", () => {
        if (btn.dataset.mode === mode) return;
        setMode(btn.dataset.mode);
        userInput.focus({ preventScroll: true });
      });
    });

    tabsEl.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      const next = mode === "login" ? "register" : "login";
      setMode(next);
      const t = tabsEl.querySelector(`.tab[data-mode="${next}"]`);
      if (t) t.focus();
    });

    userInput.addEventListener("input", () => {
      document.getElementById("field-user").classList.toggle("is-valid", userInput.value.trim().length >= 2);
    });
    emailInput.addEventListener("input", () => {
      const v = emailInput.value.trim();
      document.getElementById("field-email").classList.toggle("is-valid", v.length > 0 && emailInput.validity.valid);
    });
    passInput.addEventListener("input", updateStrength);

    const togglePassBtn = document.getElementById("btn-toggle-pass");
    togglePassBtn.addEventListener("click", () => {
      const showing = passInput.type === "text";
      passInput.type = showing ? "password" : "text";
      togglePassBtn.setAttribute("aria-pressed", String(!showing));
      togglePassBtn.setAttribute("aria-label", showing ? "显示密码" : "隐藏密码");
    });

    const capsHint = document.getElementById("caps-hint");
    function updateCaps(e) {
      if (!e.getModifierState) return;
      capsHint.classList.toggle("hidden", !e.getModifierState("CapsLock"));
    }
    passInput.addEventListener("keydown", updateCaps);
    passInput.addEventListener("keyup", updateCaps);
    passInput.addEventListener("blur", () => capsHint.classList.add("hidden"));

    const localAccount = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
    document.getElementById("account-scope").textContent =
      (localAccount ? "账号由本机服务管理。" : location.hostname ? "账号由远程服务 " + location.host + " 管理。" : "账号服务预览。") +
      "登录不会同步本地项目和会话，模型连接与额度需另行配置。";
    document.getElementById("foot-conn").textContent =
      localAccount ? "本机安全连接" : location.protocol === "https:" ? "加密连接 · " + location.host : (location.host || "本地预览");

    /* ========================================================================
       6. Form & Authorization Actions
       ======================================================================== */
    document.getElementById("auth-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const username = userInput.value.trim();
      const password = passInput.value;
      const nickname = document.getElementById("f-nick").value.trim();
      const email = emailInput.value.trim();

      document.getElementById("auth-msg").textContent = "";
      if (!username) {
        setMsg("auth-msg", mode === "register" ? "请输入用户名" : "请输入用户名或邮箱");
        userInput.focus();
        return;
      }
      if (mode === "register" && !emailInput.validity.valid) {
        setMsg("auth-msg", "请输入有效的邮箱地址");
        emailInput.focus();
        return;
      }
      if (password.length < 6) {
        setMsg("auth-msg", "密码至少 6 位");
        passInput.focus();
        return;
      }

      setLoading(btnSubmit, true);
      try {
        const endpoint = mode === "register" ? "/sso/api/register" : "/sso/api/login";
        const payload = mode === "register" ? { username, password, nickname, email } : { username, password };
        const res = await post(endpoint, payload);
        if (res.approved) {
          btnSubmit.classList.remove("loading");
          btnSubmit.classList.add("is-confirmed");
          await new Promise(r => setTimeout(r, 220));
          btnSubmit.classList.remove("is-confirmed");
          const display = (res.account && (res.account.nickname || res.account.username)) || username;
          document.getElementById("done-title").textContent = mode === "register" ? "注册成功" : "登录成功";
          document.getElementById("done-text").textContent = `已授权 ${display}，请返回 CodePulse`;
          show("done");
        }
      } catch (err) {
        setMsg("auth-msg", err.message || "操作失败");
      } finally {
        setLoading(btnSubmit, false);
      }
    });

    btnApprove.addEventListener("click", async () => {
      setLoading(btnApprove, true);
      document.getElementById("consent-msg").textContent = "";
      try {
        const res = await post("/sso/api/approve", {});
        btnApprove.classList.remove("loading");
        btnApprove.classList.add("is-confirmed");
        await new Promise(r => setTimeout(r, 220));
        btnApprove.classList.remove("is-confirmed");
        const display = (res.account && (res.account.nickname || res.account.username)) || "";
        document.getElementById("done-title").textContent = "已授权登录";
        document.getElementById("done-text").textContent = display
          ? `已授权 ${display}，请返回 CodePulse`
          : "请返回 CodePulse 继续使用";
        show("done");
      } catch (err) {
        setMsg("consent-msg", err.message || "授权失败");
      } finally {
        setLoading(btnApprove, false);
      }
    });

    document.getElementById("btn-switch-account").addEventListener("click", async (event) => {
      const btn = event.currentTarget;
      setLoading(btn, true);
      try {
        await post("/sso/api/logout", {});
        setMode("login");
        show("auth");
      } catch (err) {
        setMsg("consent-msg", err.message || "无法切换账号");
      } finally {
        setLoading(btn, false);
      }
    });

    document.querySelectorAll("[data-deny]").forEach(denyBtn => {
      denyBtn.addEventListener("click", async (event) => {
        const btn = event.currentTarget;
        setLoading(btn, true);
        try {
          await post("/sso/api/deny", {});
          document.getElementById("done-title").textContent = "已取消授权";
          document.getElementById("done-text").textContent = "可以关闭此页面";
          show("done");
        } catch (err) {
          const target = views.auth.classList.contains("hidden") ? "consent-msg" : "auth-msg";
          setMsg(target, err.message || "未能取消授权，请重试");
        } finally {
          setLoading(btn, false);
        }
      });
    });

    /* ========================================================================
       7. Preview-Only State Inspector Pill (IS_PREVIEW only)
       ======================================================================== */
    let previewBar = null;
    function syncPreviewBar(activeView) {
      if (!previewBar) return;
      const key = activeView === "auth" ? mode : activeView;
      previewBar.querySelectorAll("button").forEach(b => {
        b.classList.toggle("active", b.dataset.preview === key);
      });
    }

    if (IS_PREVIEW) {
      previewBar = document.createElement("nav");
      previewBar.className = "preview-bar";
      previewBar.setAttribute("aria-label", "预览状态切换");
      const items = [
        ["login", "登录"],
        ["register", "注册"],
        ["consent", "授权确认"],
        ["done", "已完成"],
        ["invalid", "已失效"],
      ];
      items.forEach(([key, label]) => {
        const b = document.createElement("button");
        b.type = "button";
        b.dataset.preview = key;
        b.textContent = label;
        b.addEventListener("click", () => {
          if (key === "login" || key === "register") {
            setMode(key, false);
            show("auth");
          } else if (key === "consent") {
            const sample = { username: "developer", nickname: "Developer", email: "dev@codepulse.io" };
            document.getElementById("consent-name").textContent = sample.nickname;
            document.getElementById("consent-sub").textContent = sample.email;
            renderAvatar(document.getElementById("consent-avatar"), sample);
            show("consent");
          } else if (key === "done") {
            document.getElementById("done-title").textContent = "已完成授权";
            document.getElementById("done-text").textContent = "已授权 Developer，请返回 CodePulse";
            show("done");
          } else if (key === "invalid") {
            document.getElementById("invalid-text").textContent = "授权票据已过期，请返回桌面端重新发起登录。";
            show("invalid");
          }
        });
        previewBar.appendChild(b);
      });
      document.body.appendChild(previewBar);
    }

    /* ========================================================================
       8. Initial Route
       ======================================================================== */
    if (!CTX.valid) {
      if (CTX.error) document.getElementById("invalid-text").textContent = CTX.error;
      show("invalid");
    } else if (CTX.account && !CTX.force_switch) {
      document.getElementById("consent-name").textContent = CTX.account.nickname || CTX.account.username;
      document.getElementById("consent-sub").textContent = CTX.account.email || ("@" + CTX.account.username);
      renderAvatar(document.getElementById("consent-avatar"), CTX.account);
      show("consent");
    } else {
      setMode("login", true);
      show("auth");
    }
  </script>
</body>
</html>
"""


def render_authorize_page(context: dict[str, Any]) -> str:
    """Inject JSON context safely into the authorization HTML page."""
    safe_json = (
        json.dumps(context, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return AUTHORIZE_HTML.replace("__CONTEXT_JSON__", safe_json)
