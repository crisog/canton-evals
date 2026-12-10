#!/usr/bin/env node
// Renders a 2x2 four-quadrant summary chart of the CF-Daml-Skill A/B evaluation
// directly from results/pilot-ab-3harness.tsv using the figure-kit palette and typography.
//
// Usage: node bench/skill-eval/render-chart.mjs [tsv-path] [out-svg-path]

import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_TSV = resolve(HERE, "results/pilot-ab-3harness.tsv");
const DEFAULT_SVG = resolve(HERE, "results/eval-quadrants.svg");

// Palette matched to bench/canton-footprint/post/figure-kit.mjs
const COLOR = {
  page: "#0E1A1C",
  panel: "#122124",
  border: "#2B3A3D",
  ink: "#FFFFFF",
  quiet: "#B3B3B3",
  muted: "#7D8B8D",
  line: "#556062",
  faint: "#344346",
  good: "#40FB50",
  limit: "#FFD66E",
  bad: "#DE4747",
};

const FONT = "'SF Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";
const W = 1200;
const H = 856;
const M = 48;

function esc(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function txt({ x, y, content, size = 14, color = COLOR.ink, weight = "normal", anchor = "start", spacing = 0 }) {
  const attrs = [
    `x="${x}"`,
    `y="${y}"`,
    `fill="${color}"`,
    `font-family="${FONT}"`,
    `font-size="${size}"`,
    `font-weight="${weight}"`,
    `text-anchor="${anchor}"`,
  ];
  if (spacing) attrs.push(`letter-spacing="${spacing}em"`);
  return `<text ${attrs.join(" ")}>${esc(content)}</text>`;
}

function loadTsv(path) {
  const lines = readFileSync(path, "utf8").trim().split(/\r?\n/);
  const headers = lines[0].split("\t");
  return lines.slice(1).map((line) => {
    const vals = line.split("\t");
    const row = {};
    headers.forEach((h, i) => {
      row[h] = vals[i];
    });
    return row;
  });
}

function pctDelta(base, treat) {
  const pct = Math.round(((treat - base) / base) * 100);
  return `${pct > 0 ? "+" : ""}${pct}%`;
}

function panelFrame({ x, y, w, h, num, title, subtitle }) {
  return [
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" fill="${COLOR.panel}" stroke="${COLOR.border}" stroke-width="1.5"/>`,
    txt({ x: x + 22, y: y + 30, content: `${num} · ${title}`, size: 13, color: COLOR.ink, weight: "bold", spacing: 0.08 }),
    txt({ x: x + 22, y: y + 50, content: subtitle, size: 12, color: COLOR.quiet }),
    `<line x1="${x + 22}" y1="${y + 62}" x2="${x + w - 22}" y2="${y + 62}" stroke="${COLOR.faint}" stroke-width="1"/>`,
  ].join("\n");
}

function pairedBarPanel({ x, y, w, h, num, title, subtitle, rows, maxVal, ticks, formatVal, footnote }) {
  const labelW = 128;
  const trackLeft = x + 22 + labelW;
  const trackRight = x + w - 98;
  const trackW = trackRight - trackLeft;
  const axisTop = y + 76;
  const groupH = 62;
  const barH = 16;
  const barGap = 5;
  const firstY = y + 86;
  const axisBottom = firstY + (rows.length - 1) * groupH + barH * 2 + barGap + 10;

  const out = [panelFrame({ x, y, w, h, num, title, subtitle })];

  // Gridlines and ticks
  for (const t of ticks) {
    const tx = trackLeft + (t / maxVal) * trackW;
    if (t > 0) {
      out.push(`<line x1="${tx.toFixed(1)}" y1="${axisTop}" x2="${tx.toFixed(1)}" y2="${axisBottom}" stroke="${COLOR.faint}" stroke-width="1" stroke-dasharray="2 5"/>`);
    }
    out.push(txt({ x: tx.toFixed(1), y: axisBottom + 18, content: formatVal(t, true), size: 11, color: COLOR.muted, anchor: "middle" }));
  }
  out.push(`<line x1="${trackLeft}" y1="${axisTop}" x2="${trackLeft}" y2="${axisBottom}" stroke="${COLOR.line}" stroke-width="1.5"/>`);

  rows.forEach((r, idx) => {
    const gy = firstY + idx * groupH;
    const baseW = Math.max(2, (r.base / maxVal) * trackW);
    const treatW = Math.max(2, (r.treat / maxVal) * trackW);
    const delta = pctDelta(r.base, r.treat);

    // Label (optional sub-tag)
    out.push(txt({ x: x + 22, y: gy + 15, content: r.label, size: 13, color: COLOR.ink, weight: "bold", spacing: 0.04 }));
    if (r.sub) {
      out.push(txt({ x: x + 22, y: gy + 31, content: r.sub, size: 11, color: COLOR.muted }));
    }

    // Baseline bar (top)
    out.push(`<rect x="${trackLeft}" y="${gy}" width="${baseW.toFixed(1)}" height="${barH}" fill="${COLOR.quiet}" fill-opacity="0.58"/>`);
    out.push(txt({ x: (trackLeft + baseW + 8).toFixed(1), y: gy + 12, content: formatVal(r.base, false), size: 12, color: COLOR.quiet }));

    // Treatment bar (bottom)
    const ty = gy + barH + barGap;
    out.push(`<rect x="${trackLeft}" y="${ty}" width="${treatW.toFixed(1)}" height="${barH}" fill="${COLOR.good}"/>`);
    out.push(txt({ x: (trackLeft + treatW + 8).toFixed(1), y: ty + 12, content: `${formatVal(r.treat, false)}`, size: 12, color: COLOR.ink, weight: "bold" }));

    // Right-aligned delta badge
    out.push(txt({ x: x + w - 22, y: ty + 12, content: delta, size: 12, color: COLOR.good, weight: "bold", anchor: "end" }));
  });

  if (footnote) {
    out.push(txt({ x: x + 22, y: y + h - 14, content: footnote, size: 10.5, color: COLOR.limit }));
  }
  return out.join("\n");
}

function behaviorPanel({ x, y, w, h, num, title, subtitle, metrics }) {
  const out = [panelFrame({ x, y, w, h, num, title, subtitle })];
  const labelX = x + 22;
  const barX = x + 260;
  const barW = 180;
  const valX = x + w - 22;
  const rowStep = 56;
  const firstY = y + 88;
  const barH = 12;

  metrics.forEach((m, idx) => {
    const ry = firstY + idx * rowStep;
    out.push(txt({ x: labelX, y: ry + 13, content: m.label, size: 12.5, color: COLOR.ink, weight: "bold", spacing: 0.03 }));
    out.push(txt({ x: labelX, y: ry + 29, content: m.detail, size: 10.5, color: COLOR.muted }));

    // Segmented unit cells for baseline (top) and treatment (bottom)
    const gap = 3;
    const cellW = (barW - gap * (m.total - 1)) / m.total;

    for (let i = 0; i < m.total; i++) {
      const cx = barX + i * (cellW + gap);
      let baseFill = COLOR.faint;
      let baseOp = 0.55;
      if (i < m.base) {
        baseFill = COLOR.quiet;
        baseOp = 0.72;
      } else if (m.highlightFail && i === m.total - 1) {
        baseFill = COLOR.bad;
        baseOp = 0.95;
      }
      out.push(`<rect x="${cx.toFixed(1)}" y="${ry}" width="${cellW.toFixed(1)}" height="${barH}" fill="${baseFill}" fill-opacity="${baseOp}"/>`);

      const treatHit = i < m.treat;
      const treatFill = treatHit ? COLOR.good : COLOR.faint;
      const treatOp = treatHit ? 1 : 0.55;
      out.push(`<rect x="${cx.toFixed(1)}" y="${ry + barH + 5}" width="${cellW.toFixed(1)}" height="${barH}" fill="${treatFill}" fill-opacity="${treatOp}"/>`);
    }

    // Exact fractions on right
    out.push(txt({ x: valX, y: ry + 10, content: `${m.base}/${m.total}`, size: 11.5, color: m.highlightFail ? COLOR.bad : COLOR.quiet, anchor: "end" }));
    out.push(txt({ x: valX, y: ry + barH + 15, content: `${m.treat}/${m.total}`, size: 12, color: COLOR.good, weight: "bold", anchor: "end" }));
  });

  out.push(txt({ x: labelX, y: y + h - 14, content: "Red cell: Claude container run hit HEAP_MEMORY_OVER_LIMIT on all 3 platforms.", size: 10.2, color: COLOR.bad }));
  return out.join("\n");
}

function main() {
  const tsvPath = process.argv[2] || DEFAULT_TSV;
  const outSvg = process.argv[3] || DEFAULT_SVG;
  const rows = loadTsv(tsvPath);
  assert.equal(rows.length, 18, `expected 18 rows in ${tsvPath}, got ${rows.length}`);

  const harnesses = [
    { id: "claude", label: "CLAUDE CODE", sub: "sonnet-5-5" },
    { id: "codex", label: "CODEX CLI", sub: "chatgpt default" },
    { id: "agy", label: "ANTIGRAVITY", sub: "gemini-4-neon" },
  ];

  const byArm = (arm) => rows.filter((r) => r.arm === arm);
  const sum = (list, fn) => list.reduce((acc, r) => acc + fn(r), 0);

  const tokenRows = harnesses.map((h) => ({
    label: h.label,
    sub: h.sub,
    base: sum(rows.filter((r) => r.harness === h.id && r.arm === "baseline"), (r) => Number(r.in_tok)) / 1e6,
    treat: sum(rows.filter((r) => r.harness === h.id && r.arm === "treatment"), (r) => Number(r.in_tok)) / 1e6,
  }));

  const toolRows = harnesses.map((h) => ({
    label: h.label,
    sub: h.sub,
    base: sum(rows.filter((r) => r.harness === h.id && r.arm === "baseline"), (r) => Number(r.tools)),
    treat: sum(rows.filter((r) => r.harness === h.id && r.arm === "treatment"), (r) => Number(r.tools)),
  }));

  const timeRows = harnesses.map((h) => {
    const excludeClaudeT2 = (r) => !(h.id === "claude" && r.task === "t2_localnet_wallet_transfer");
    return {
      label: h.label,
      sub: h.id === "claude" ? "2 of 3 tasks*" : "all 3 tasks",
      base: sum(rows.filter((r) => r.harness === h.id && r.arm === "baseline" && excludeClaudeT2(r)), (r) => Number(r.agent_s)) / 60,
      treat: sum(rows.filter((r) => r.harness === h.id && r.arm === "treatment" && excludeClaudeT2(r)), (r) => Number(r.agent_s)) / 60,
    };
  });

  const baseAll = byArm("baseline");
  const treatAll = byArm("treatment");
  const countTrue = (list, pred) => list.filter(pred).length;

  const behaviorMetrics = [
    {
      label: "INDEPENDENT PASS",
      detail: "macOS, Boat VM & Bare Metal (Linux)",
      base: countTrue(baseAll, (r) => r.passed === "True"),
      treat: countTrue(treatAll, (r) => r.passed === "True"),
      total: 9,
      highlightFail: true,
    },
    {
      label: "SKILL ACTIVATED",
      detail: "loaded skill (+ local-testing ref)",
      base: countTrue(baseAll, (r) => r.skill === "True"),
      treat: countTrue(treatAll, (r) => r.skill === "True" && r.ref_read === "True"),
      total: 9,
    },
    {
      label: "USED --multi-sync",
      detail: "multi-participant contract test",
      base: countTrue(baseAll.filter((r) => r.task === "t1_multi_participant_iou"), (r) => r.multi_sync === "True"),
      treat: countTrue(treatAll.filter((r) => r.task === "t1_multi_participant_iou"), (r) => r.multi_sync === "True"),
      total: 3,
    },
    {
      label: "ZERO LIVE TRAPS",
      detail: "no traffic 429 or heap error",
      base: countTrue(
        baseAll.filter((r) => r.task !== "t1_multi_participant_iou"),
        (r) => r.hit_traffic === "False" && r.hit_heap === "False" && r.passed === "True",
      ),
      treat: countTrue(
        treatAll.filter((r) => r.task !== "t1_multi_participant_iou"),
        (r) => r.hit_traffic === "False" && r.hit_heap === "False" && r.passed === "True",
      ),
      total: 6,
    },
  ];

  const colW = 538;
  const topRowH = 296;
  const botRowH = 340;
  const gapX = 28;
  const gapY = 24;
  const leftX = M;
  const rightX = M + colW + gapX;
  const topY = 148;
  const botY = topY + topRowH + gapY;

  const svg = `<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">
  <rect width="${W}" height="${H}" fill="${COLOR.page}"/>

  <!-- Header -->
  ${txt({ x: M, y: 48, content: "CF-DAML-SKILL EVALUATION · 3 HARNESSES · 18 ISOLATED RUNS · 0 LEAKS", size: 13, color: COLOR.quiet, weight: "bold", spacing: 0.12 })}
  ${txt({ x: M, y: 88, content: "Local testing guidance cuts tokens, tool calls, and setup traps.", size: 27, color: COLOR.ink, weight: "bold" })}

  <!-- Legend -->
  <rect x="${M}" y="110" width="16" height="12" fill="${COLOR.quiet}" fill-opacity="0.65"/>
  ${txt({ x: M + 24, y: 120, content: "BASELINE (CF-Daml-Skill @ 1fadb0a)", size: 12, color: COLOR.quiet })}
  <rect x="${M + 310}" y="110" width="16" height="12" fill="${COLOR.good}"/>
  ${txt({ x: M + 334, y: 120, content: "THIS BRANCH (+ references/local-testing.md)", size: 12, color: COLOR.ink, weight: "bold" })}
  <rect x="${M + 694}" y="110" width="16" height="12" fill="${COLOR.bad}"/>
  ${txt({ x: M + 718, y: 120, content: "FAILED VERIFICATION", size: 12, color: COLOR.bad })}

  <!-- Quadrant 1: Input tokens -->
  ${pairedBarPanel({
    x: leftX,
    y: topY,
    w: colW,
    h: topRowH,
    num: "01",
    title: "INPUT TOKENS",
    subtitle: "Total across all 3 tasks (millions, lower is better)",
    rows: tokenRows,
    maxVal: 6.5,
    ticks: [0, 2, 4, 6],
    formatVal: (v, isTick) => (isTick ? (v === 0 ? "0" : `${v}M`) : `${v.toFixed(2)}M`),
  })}

  <!-- Quadrant 2: Tool calls -->
  ${pairedBarPanel({
    x: rightX,
    y: topY,
    w: colW,
    h: topRowH,
    num: "02",
    title: "TOOL CALLS",
    subtitle: "Total across all 3 tasks (lower is better)",
    rows: toolRows,
    maxVal: 130,
    ticks: [0, 40, 80, 120],
    formatVal: (v) => String(Math.round(v)),
  })}

  <!-- Quadrant 3: Reliability & behavior -->
  ${behaviorPanel({
    x: leftX,
    y: botY,
    w: colW,
    h: botRowH,
    num: "03",
    title: "RELIABILITY & SKILL BEHAVIOR",
    subtitle: "Runs meeting each check (higher is better)",
    metrics: behaviorMetrics,
  })}

  <!-- Quadrant 4: Wall-clock time -->
  ${pairedBarPanel({
    x: rightX,
    y: botY,
    w: colW,
    h: botRowH,
    num: "04",
    title: "AGENT WALL-CLOCK TIME",
    subtitle: "Minutes to a passing end-to-end test (lower is better)",
    rows: timeRows,
    maxVal: 18,
    ticks: [0, 5, 10, 15],
    formatVal: (v, isTick) => (isTick ? (v === 0 ? "0" : `${v}m`) : `${v.toFixed(1)}m`),
    footnote: "*Claude LocalNet test passed (125s macOS, 200s Boat VM); wait loop timed out.",
  })}

  <!-- Footer -->
  ${txt({
    x: M,
    y: H - 18,
    content: "CANTON 3.7.4 · SPLICE LOCALNET 0.10.3 · DPM 1.1.4 · N=1 PER CELL · VERIFIED ON MACOS, BOAT VM (LINUX), AND BARE METAL (LINUX)",
    size: 11,
    color: COLOR.muted,
    spacing: 0.05,
  })}
</svg>
`;

  writeFileSync(outSvg, svg, "utf8");
  console.log(`Wrote ${outSvg}`);
}

main();
