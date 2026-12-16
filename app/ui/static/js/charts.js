/**
 * Responsive HTML5 Canvas time-series charts using live VaultNoir CSS tokens.
 * Zero raw colour literals: all palette colours resolve from --vwnr-* via getComputedStyle.
 */

const activeCharts = new Map();
let themeObserver = null;

export function readVaultNoirTokens() {
  const styles = getComputedStyle(document.documentElement);
  const get = (name) => styles.getPropertyValue(name).trim() || "currentColor";
  return {
    bg: get("--vwnr-bg"),
    surface: get("--vwnr-surface"),
    surface2: get("--vwnr-surface-2"),
    line: get("--vwnr-line"),
    line2: get("--vwnr-line-2"),
    text: get("--vwnr-text"),
    muted: get("--vwnr-muted"),
    accent: get("--vwnr-accent"),
    cat1: get("--vwnr-cat-1"),
    cat2: get("--vwnr-cat-2"),
    cat3: get("--vwnr-cat-3"),
    cat4: get("--vwnr-cat-4"),
    cat5: get("--vwnr-cat-5"),
    ramp1: get("--vwnr-ramp-1"),
    ramp2: get("--vwnr-ramp-2"),
    ramp3: get("--vwnr-ramp-3"),
    ramp4: get("--vwnr-ramp-4"),
    ramp5: get("--vwnr-ramp-5"),
    fontMono: get("--vwnr-font-mono"),
  };
}

function ensureThemeObserver() {
  if (themeObserver) return;
  themeObserver = new MutationObserver(() => {
    for (const entry of activeCharts.values()) {
      drawLineChart(entry.canvas, entry.config);
    }
  });
  themeObserver.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-theme", "data-accent"],
  });
}

function formatAxisTime(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export function drawLineChart(canvas, config) {
  if (!canvas) return;
  ensureThemeObserver();

  const existing = activeCharts.get(canvas);
  if (!existing) {
    const ro = new ResizeObserver(() => {
      const current = activeCharts.get(canvas);
      if (current) drawLineChart(canvas, current.config);
    });
    if (canvas.parentElement) ro.observe(canvas.parentElement);
    activeCharts.set(canvas, { config, ro });
  } else {
    existing.config = config;
  }

  const rect = canvas.parentElement?.getBoundingClientRect() || canvas.getBoundingClientRect();
  const width = Math.max(240, Math.floor(rect.width || 480));
  const height = Math.max(160, Math.floor(rect.height || 220));
  const dpr = Math.min(window.devicePixelRatio || 1, 2);

  canvas.width = width * dpr;
  canvas.height = height * dpr;

  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const tokens = readVaultNoirTokens();
  const series = config.series || [];
  const samples = config.samples || [];
  const formatY = config.formatY || ((v) => String(Math.round(v)));

  // Clear with surface colour
  ctx.fillStyle = tokens.surface;
  ctx.fillRect(0, 0, width, height);

  const pad = { top: 14, right: 16, bottom: 26, left: 58 };
  const plotW = Math.max(40, width - pad.left - pad.right);
  const plotH = Math.max(40, height - pad.top - pad.bottom);

  let maxVal = 0;
  for (const s of series) {
    for (const sample of samples) {
      const val = Number(s.accessor(sample) || 0);
      if (val > maxVal) maxVal = val;
    }
  }
  if (maxVal <= 0) maxVal = 1;
  maxVal *= 1.12;

  // Grid lines & Y-axis labels
  const gridSteps = 4;
  ctx.font = `11px ${tokens.fontMono}`;
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";

  for (let i = 0; i <= gridSteps; i += 1) {
    const ratio = i / gridSteps;
    const y = pad.top + plotH - ratio * plotH;
    ctx.strokeStyle = tokens.line;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();

    ctx.fillStyle = tokens.muted;
    ctx.fillText(formatY(maxVal * ratio), pad.left - 8, y);
  }

  if (samples.length === 0) {
    ctx.fillStyle = tokens.muted;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("No telemetry samples in selected window", pad.left + plotW / 2, pad.top + plotH / 2);
    return;
  }

  // X-axis labels (start, mid, end)
  ctx.fillStyle = tokens.muted;
  ctx.textBaseline = "top";
  const xIndices =
    samples.length === 1
      ? [0]
      : [0, Math.floor((samples.length - 1) / 2), samples.length - 1];
  for (const idx of xIndices) {
    const x =
      samples.length === 1
        ? pad.left + plotW / 2
        : pad.left + (idx / (samples.length - 1)) * plotW;
    ctx.textAlign = idx === 0 ? "left" : idx === samples.length - 1 ? "right" : "center";
    ctx.fillText(formatAxisTime(samples[idx].ts), x, pad.top + plotH + 8);
  }

  // Series lines + soft fills using globalAlpha + token colour
  for (const s of series) {
    const color = tokens[s.tokenKey] || tokens.accent;
    const pts = samples.map((sample, idx) => {
      const val = Math.max(0, Number(s.accessor(sample) || 0));
      const x =
        samples.length === 1
          ? pad.left + plotW / 2
          : pad.left + (idx / (samples.length - 1)) * plotW;
      const y = pad.top + plotH - (val / maxVal) * plotH;
      return { x, y };
    });

    if (s.fill && pts.length > 1) {
      ctx.save();
      ctx.globalAlpha = 0.14;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.moveTo(pts[0].x, pad.top + plotH);
      for (const p of pts) ctx.lineTo(p.x, p.y);
      ctx.lineTo(pts[pts.length - 1].x, pad.top + plotH);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
    }

    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.beginPath();
    pts.forEach((p, idx) => {
      if (idx === 0) ctx.moveTo(p.x, p.y);
      else ctx.lineTo(p.x, p.y);
    });
    ctx.stroke();

    // Draw latest dot
    const last = pts[pts.length - 1];
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(last.x, last.y, 3, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }
}

export function unregisterChartsIn(container) {
  if (!container) return;
  for (const [canvas, entry] of activeCharts.entries()) {
    if (container.contains(canvas)) {
      entry.ro?.disconnect();
      activeCharts.delete(canvas);
    }
  }
}
