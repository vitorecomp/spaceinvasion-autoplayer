import { fmtCompactLocal, type HourlyProdPoint, type LootRecycleBucket } from "./scannerHudTelemetry";

function safeGetCanvas2dContext(
  canvas: HTMLCanvasElement | null
): CanvasRenderingContext2D | null {
  if (!canvas || typeof canvas.getContext !== "function") return null;
  const isJsdom =
    typeof navigator !== "undefined" && /jsdom/i.test(String(navigator.userAgent || ""));
  if (isJsdom && !Object.prototype.hasOwnProperty.call(canvas, "getContext")) {
    return null;
  }
  try {
    return canvas.getContext("2d");
  } catch {
    return null;
  }
}

export function fmtBucketClock(tsSec: number, minutePrecision: boolean): string {
  if (!Number.isFinite(tsSec) || tsSec <= 0) return "—";
  const d = new Date(tsSec * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = minutePrecision ? String(d.getMinutes()).padStart(2, "0") : "00";
  return `${hh}:${mm}`;
}

export function drawHourlyProductionModalChart(
  canvas: HTMLCanvasElement | null,
  series: HourlyProdPoint[],
  opts: { showBreakdown: boolean; hoverIndex: number | null }
): { padL: number; padR: number; plotW: number } {
  const padL = 68;
  const padR = 20;
  const padT = 18;
  const padB = 34;
  const ctx = safeGetCanvas2dContext(canvas);
  if (!canvas || !ctx) return { padL, padR, plotW: 600 };

  const rect =
    typeof canvas.getBoundingClientRect === "function"
      ? canvas.getBoundingClientRect()
      : { width: 920, height: 360 };
  const cssW = Math.max(320, Math.round(rect.width || 920));
  const cssH = Math.max(220, Math.round(rect.height || 360));
  const dpr = Math.min(
    2,
    Math.max(1, typeof window !== "undefined" ? Number(window.devicePixelRatio || 1) : 1)
  );
  if (canvas.width !== cssW * dpr || canvas.height !== cssH * dpr) {
    canvas.width = cssW * dpr;
    canvas.height = cssH * dpr;
  }
  const plotW = Math.max(40, cssW - padL - padR);
  const plotH = Math.max(40, cssH - padT - padB);

  ctx.save();
  ctx.scale(dpr, dpr);
  ctx.fillStyle = "#081012";
  ctx.fillRect(0, 0, cssW, cssH);

  if (series.length === 0) {
    ctx.fillStyle = "#9eb3b8";
    ctx.font = '12px "JetBrains Mono", ui-monospace, monospace';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("No hourly production history recorded yet.", cssW / 2, cssH / 2);
    ctx.restore();
    return { padL, padR, plotW };
  }

  const maxTotal = Math.max(1, ...series.map((p) => p.total));
  const minVal = opts.showBreakdown ? 0 : Math.max(0, Math.min(...series.map((p) => p.total)) * 0.92);
  const ySpan = Math.max(1, maxTotal - minVal);
  const yFor = (v: number) => padT + (1 - Math.max(0, Math.min(1, (v - minVal) / ySpan))) * plotH;
  const xFor = (idx: number) =>
    series.length === 1 ? padL + plotW * 0.5 : padL + (idx / (series.length - 1)) * plotW;

  // Horizontal grid + Y-axis ticks
  ctx.font = '11px "JetBrains Mono", ui-monospace, monospace';
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i += 1) {
    const frac = i / 4;
    const val = minVal + (1 - frac) * ySpan;
    const y = Math.round(padT + frac * plotH) + 0.5;
    ctx.strokeStyle = i === 4 ? "#243135" : "#132024";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(cssW - padR, y);
    ctx.stroke();

    ctx.fillStyle = "#9eb3b8";
    ctx.fillText(`${fmtCompactLocal(val)}/h`, padL - 8, y);
  }

  // X-axis time ticks
  const tickCount = Math.min(6, series.length);
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  for (let t = 0; t < tickCount; t += 1) {
    const idx =
      tickCount === 1 ? 0 : Math.round((t / (tickCount - 1)) * (series.length - 1));
    const x = xFor(idx);
    ctx.fillStyle = "#9eb3b8";
    ctx.fillText(fmtBucketClock(series[idx].minuteBucket, true), x, cssH - padB + 10);
  }

  // Area fill under Total curve
  const areaGrad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
  areaGrad.addColorStop(0, "rgba(22, 236, 152, 0.28)");
  areaGrad.addColorStop(0.75, "rgba(50, 232, 255, 0.07)");
  areaGrad.addColorStop(1, "rgba(50, 232, 255, 0.01)");
  ctx.beginPath();
  ctx.moveTo(xFor(0), padT + plotH);
  series.forEach((pt, idx) => ctx.lineTo(xFor(idx), yFor(pt.total)));
  ctx.lineTo(xFor(series.length - 1), padT + plotH);
  ctx.closePath();
  ctx.fillStyle = areaGrad;
  ctx.fill();

  const drawCurve = (vals: number[], color: string, width: number, glow: boolean) => {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    if (glow) {
      ctx.shadowColor = "rgba(22, 236, 152, 0.45)";
      ctx.shadowBlur = 6;
    }
    ctx.beginPath();
    vals.forEach((v, idx) => {
      const x = xFor(idx);
      const y = yFor(v);
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
  };

  if (opts.showBreakdown) {
    drawCurve(series.map((p) => p.pig), "#b9c8cc", 1.35, false);
    drawCurve(series.map((p) => p.met), "#efb03b", 1.35, false);
    drawCurve(series.map((p) => p.kry), "#32e8ff", 1.35, false);
    drawCurve(series.map((p) => p.spi), "#ff8f97", 1.35, false);
  }
  drawCurve(series.map((p) => p.total), "#16ec98", 2.2, true);

  if (opts.hoverIndex !== null && opts.hoverIndex >= 0 && opts.hoverIndex < series.length) {
    const pt = series[opts.hoverIndex];
    const hx = xFor(opts.hoverIndex);
    const hy = yFor(pt.total);
    ctx.strokeStyle = "rgba(50, 232, 255, 0.55)";
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(hx, padT);
    ctx.lineTo(hx, padT + plotH);
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.fillStyle = "rgba(50, 232, 255, 0.35)";
    ctx.beginPath();
    ctx.arc(hx, hy, 6, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = "#32e8ff";
    ctx.beginPath();
    ctx.arc(hx, hy, 3, 0, Math.PI * 2);
    ctx.fill();
  }

  ctx.restore();
  return { padL, padR, plotW };
}

export function drawLootRecycleModalChart(
  canvas: HTMLCanvasElement | null,
  buckets: LootRecycleBucket[],
  opts: { hoverIndex: number | null }
): { padL: number; padR: number; plotW: number } {
  const padL = 68;
  const padR = 20;
  const padT = 18;
  const padB = 34;
  const ctx = safeGetCanvas2dContext(canvas);
  if (!canvas || !ctx) return { padL, padR, plotW: 600 };

  const rect =
    typeof canvas.getBoundingClientRect === "function"
      ? canvas.getBoundingClientRect()
      : { width: 920, height: 360 };
  const cssW = Math.max(320, Math.round(rect.width || 920));
  const cssH = Math.max(220, Math.round(rect.height || 360));
  const dpr = Math.min(
    2,
    Math.max(1, typeof window !== "undefined" ? Number(window.devicePixelRatio || 1) : 1)
  );
  if (canvas.width !== cssW * dpr || canvas.height !== cssH * dpr) {
    canvas.width = cssW * dpr;
    canvas.height = cssH * dpr;
  }
  const plotW = Math.max(40, cssW - padL - padR);
  const plotH = Math.max(40, cssH - padT - padB);
  const baseY = padT + plotH;

  ctx.save();
  ctx.scale(dpr, dpr);
  ctx.fillStyle = "#081012";
  ctx.fillRect(0, 0, cssW, cssH);

  if (buckets.length === 0) {
    ctx.fillStyle = "#9eb3b8";
    ctx.font = '12px "JetBrains Mono", ui-monospace, monospace';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("No stolen or recycled buckets recorded yet.", cssW / 2, cssH / 2);
    ctx.restore();
    return { padL, padR, plotW };
  }

  const maxTotal = Math.max(1, ...buckets.map((b) => b.total));
  ctx.font = '11px "JetBrains Mono", ui-monospace, monospace';
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (let i = 0; i <= 4; i += 1) {
    const frac = i / 4;
    const val = (1 - frac) * maxTotal;
    const y = Math.round(padT + frac * plotH) + 0.5;
    ctx.strokeStyle = i === 4 ? "#243135" : "#132024";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(cssW - padR, y);
    ctx.stroke();

    ctx.fillStyle = "#9eb3b8";
    ctx.fillText(fmtCompactLocal(val), padL - 8, y);
  }

  const count = buckets.length;
  const gap = count > 36 ? 2 : 5;
  const barW = Math.max(4, (plotW - gap * Math.max(0, count - 1)) / count);
  const labelEvery = Math.max(1, Math.ceil(count / 10));

  buckets.forEach((b, idx) => {
    const x = padL + idx * (barW + gap);
    const isHover = opts.hoverIndex === idx;
    if (isHover) {
      ctx.fillStyle = "rgba(232, 239, 241, 0.06)";
      ctx.fillRect(x - 1, padT, barW + 2, plotH);
    }
    if (b.total <= 0) {
      ctx.fillStyle = "#192a2f";
      ctx.fillRect(x, baseY - 2, barW, 2);
    } else {
      const totalH = Math.max(3, Math.min(plotH, (b.total / maxTotal) * plotH));
      let stolenH = b.stolen > 0 ? Math.max(2, (b.stolen / b.total) * totalH) : 0;
      let recycledH = b.recycled > 0 ? Math.max(2, totalH - stolenH) : 0;
      if (stolenH + recycledH > plotH) {
        const sc = plotH / (stolenH + recycledH);
        stolenH *= sc;
        recycledH *= sc;
      }
      if (stolenH > 0) {
        ctx.fillStyle = "#efb03b";
        ctx.fillRect(x, baseY - stolenH, barW, stolenH);
      }
      if (recycledH > 0) {
        ctx.fillStyle = "#32e8ff";
        ctx.fillRect(x, baseY - stolenH - recycledH, barW, recycledH);
      }
      if (isHover) {
        ctx.strokeStyle = "#e8eff1";
        ctx.lineWidth = 1.25;
        ctx.strokeRect(x + 0.5, baseY - stolenH - recycledH + 0.5, barW - 1, stolenH + recycledH - 1);
      }
    }

    if (idx % labelEvery === 0 || idx === count - 1) {
      ctx.fillStyle = "#9eb3b8";
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      ctx.fillText(fmtBucketClock(b.hourBucket, false), x + barW / 2, baseY + 10);
    }
  });

  ctx.restore();
  return { padL, padR, plotW };
}
