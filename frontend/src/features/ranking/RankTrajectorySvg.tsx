import React, { useMemo, useState } from "react";
import { finiteNum } from "../../utils/formatters";
import {
  ATTACK_ZONE_BANDS,
  type ChartScaleMode,
  type ProgressionBucket,
  fmtCompactPts,
} from "./rankingHelpers";

export interface RankTrajectorySvgProps {
  samples?: Array<Record<string, any>> | null;
  buckets?: ProgressionBucket[];
  selectedKey?: string | null;
  scale?: ChartScaleMode;
  showCompound?: boolean;
  showSteady?: boolean;
  showAzLines?: boolean;
  onSelectBucket?: (key: string) => void;
}

const CHART_W = 920;
const CHART_H = 320;
const PAD_L = 74;
const PAD_R = 22;
const PAD_T = 26;
const PAD_B = 38;
const PLOT_W = CHART_W - PAD_L - PAD_R;
const PLOT_H = CHART_H - PAD_T - PAD_B;

function buildFallbackBuckets(samples: Array<Record<string, any>> | null | undefined): ProgressionBucket[] {
  if (!Array.isArray(samples)) return [];
  const out: ProgressionBucket[] = [];
  for (let i = 0; i < samples.length; i += 1) {
    const pts = finiteNum(samples[i]?.server_points, null) ?? finiteNum(samples[i]?.estimated_points, null);
    if (pts === null) continue;
    const isLast = i === samples.length - 1;
    out.push({
      key: `sample_${i}`,
      label: isLast ? "Latest Observation" : `Sample ${i + 1}`,
      short_label: isLast ? "NOW" : `#${i + 1}`,
      start_day: "",
      end_day: "",
      offset: isLast ? 0 : i - (samples.length - 1),
      kind: isLast ? "current" : "past",
      actual_points: pts,
      actual_delta: null,
      actual_rank: finiteNum(samples[i]?.server_rank, null),
      rank_delta: null,
      steady_points: isLast ? pts : null,
      steady_delta: null,
      compound_points: isLast ? pts : null,
      compound_delta: null,
      az_label: "",
      steady_az: null,
      speedup_factor: null,
      pts_per_day: null,
      est_rank: finiteNum(samples[i]?.server_rank, null),
      planets: null,
    });
  }
  return out;
}

export const RankTrajectorySvg: React.FC<RankTrajectorySvgProps> = ({
  samples,
  buckets,
  selectedKey,
  scale = "linear",
  showCompound = true,
  showSteady = true,
  showAzLines = true,
  onSelectBucket,
}) => {
  const [hoveredKey, setHoveredKey] = useState<string | null>(null);

  const seriesBuckets = useMemo(() => {
    if (Array.isArray(buckets) && buckets.length > 0) return buckets;
    return buildFallbackBuckets(samples);
  }, [buckets, samples]);

  const toScale = (val: number): number => {
    if (scale === "log") {
      return Math.log10(Math.max(1, val));
    }
    return val;
  };

  const fromScale = (t: number): number => {
    if (scale === "log") {
      const pow = Math.pow(10, t);
      return Number.isFinite(pow) ? pow : 1;
    }
    return t;
  };

  const geometry = useMemo(() => {
    const finiteValues: number[] = [];
    for (const b of seriesBuckets) {
      if (b.kind !== "future" && b.actual_points !== null && Number.isFinite(b.actual_points)) {
        finiteValues.push(b.actual_points);
      }
      if (showCompound && b.kind !== "past" && b.compound_points !== null && Number.isFinite(b.compound_points)) {
        finiteValues.push(b.compound_points);
      }
      if (showSteady && b.kind !== "past" && b.steady_points !== null && Number.isFinite(b.steady_points)) {
        finiteValues.push(b.steady_points);
      }
    }

    if (finiteValues.length === 0 || seriesBuckets.length === 0) {
      return null;
    }

    const scaledVals = finiteValues.map(toScale).filter((v) => Number.isFinite(v));
    if (scaledVals.length === 0) return null;

    let minT = Math.min(...scaledVals);
    let maxT = Math.max(...scaledVals);
    if (!Number.isFinite(minT) || !Number.isFinite(maxT)) return null;

    if (Math.abs(maxT - minT) < 1e-6) {
      const pad = scale === "log" ? 0.4 : Math.max(1, Math.abs(minT) * 0.1 || 10);
      minT = scale === "linear" ? Math.max(0, minT - pad) : minT - pad;
      maxT = maxT + pad;
    } else {
      const span = maxT - minT;
      minT = scale === "linear" ? Math.max(0, minT - span * 0.06) : Math.max(0, minT - span * 0.06);
      maxT = maxT + span * 0.08;
    }
    const spanT = Math.max(1e-6, maxT - minT);

    const n = seriesBuckets.length;
    const xAt = (idx: number): number => {
      if (n <= 1) return PAD_L + PLOT_W / 2;
      const raw = PAD_L + (idx / (n - 1)) * PLOT_W;
      return Number.isFinite(raw) ? raw : PAD_L;
    };
    const yAt = (val: number): number => {
      const t = toScale(val);
      const ratio = (t - minT) / spanT;
      const raw = PAD_T + PLOT_H - ratio * PLOT_H;
      const clamped = Math.max(PAD_T, Math.min(PAD_T + PLOT_H, raw));
      return Number.isFinite(clamped) ? clamped : PAD_T + PLOT_H / 2;
    };

    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((frac) => {
      const tVal = minT + frac * spanT;
      const y = PAD_T + PLOT_H - frac * PLOT_H;
      return { y, label: fmtCompactPts(fromScale(tVal)) };
    });

    const minRawVal = fromScale(minT);
    const maxRawVal = fromScale(maxT);

    // Optional AZ reference lines filtered strictly inside visible Y bounds with spacing guard
    const azLines: Array<{ zone: number; label: string; y: number }> = [];
    if (showAzLines) {
      let lastAzY = Number.POSITIVE_INFINITY;
      for (const band of ATTACK_ZONE_BANDS) {
        if (band.zone <= 1) continue;
        if (band.minPts > minRawVal * 1.03 && band.minPts < maxRawVal * 0.97) {
          const y = yAt(band.minPts);
          if (Math.abs(lastAzY - y) >= 28 && y >= PAD_T + 14 && y <= PAD_T + PLOT_H - 12) {
            azLines.push({
              zone: band.zone,
              label: `${band.label} · ${fmtCompactPts(band.minPts)}`,
              y,
            });
            lastAzY = y;
          }
          if (azLines.length >= 4) break;
        }
      }
    }

    const actualPts: Array<{ x: number; y: number; idx: number }> = [];
    const compoundPts: Array<{ x: number; y: number; idx: number }> = [];
    const steadyPts: Array<{ x: number; y: number; idx: number }> = [];
    const bandPairs: Array<{ x: number; yTop: number; yBot: number }> = [];

    let todayIdx = seriesBuckets.findIndex((b) => b.kind === "current" || b.offset === 0);
    if (todayIdx < 0) {
      todayIdx = seriesBuckets.findIndex((b) => b.kind !== "future");
    }

    for (let i = 0; i < n; i += 1) {
      const b = seriesBuckets[i];
      const x = xAt(i);
      if (b.kind !== "future" && b.actual_points !== null && Number.isFinite(b.actual_points)) {
        actualPts.push({ x, y: yAt(b.actual_points), idx: i });
      }
      const hasComp =
        showCompound && b.kind !== "past" && b.compound_points !== null && Number.isFinite(b.compound_points);
      const hasSteady =
        showSteady && b.kind !== "past" && b.steady_points !== null && Number.isFinite(b.steady_points);
      if (hasComp) {
        compoundPts.push({ x, y: yAt(b.compound_points!), idx: i });
      }
      if (hasSteady) {
        steadyPts.push({ x, y: yAt(b.steady_points!), idx: i });
      }
      if (hasComp && hasSteady) {
        const yc = yAt(b.compound_points!);
        const ys = yAt(b.steady_points!);
        bandPairs.push({ x, yTop: Math.min(yc, ys), yBot: Math.max(yc, ys) });
      }
    }

    const bandPolygon =
      bandPairs.length >= 2
        ? [
            ...bandPairs.map((p) => `${p.x.toFixed(1)},${p.yTop.toFixed(1)}`),
            ...bandPairs.slice().reverse().map((p) => `${p.x.toFixed(1)},${p.yBot.toFixed(1)}`),
          ].join(" ")
        : "";

    // X-axis ticks (max ~8 non-overlapping labels)
    const xTicks: Array<{ x: number; label: string; isCurrent: boolean }> = [];
    const step = Math.max(1, Math.ceil(n / 7));
    let lastTickX = -999;
    for (let i = 0; i < n; i += 1) {
      const isEdge = i === 0 || i === n - 1 || i === todayIdx;
      if (!isEdge && i % step !== 0) continue;
      const x = xAt(i);
      if (!isEdge && x - lastTickX < 84) continue;
      if (isEdge && xTicks.length > 0 && x - lastTickX < 48 && i !== n - 1) continue;
      if (i === n - 1 && xTicks.length > 0 && x - xTicks[xTicks.length - 1].x < 54) {
        xTicks.pop();
      }
      xTicks.push({
        x,
        label: seriesBuckets[i].short_label || seriesBuckets[i].key,
        isCurrent: i === todayIdx,
      });
      lastTickX = x;
    }

    return {
      xAt,
      yAt,
      yTicks,
      azLines,
      todayIdx,
      todayX: todayIdx >= 0 ? xAt(todayIdx) : null,
      actualPts,
      compoundPts,
      steadyPts,
      bandPolygon,
      xTicks,
    };
  }, [seriesBuckets, scale, showCompound, showSteady, showAzLines]);

  const activeKey = hoveredKey ?? selectedKey ?? null;
  const activeIdx = useMemo(() => {
    if (!geometry || seriesBuckets.length === 0) return -1;
    if (activeKey) {
      const found = seriesBuckets.findIndex((b) => b.key === activeKey);
      if (found >= 0) return found;
    }
    return geometry.todayIdx >= 0 ? geometry.todayIdx : seriesBuckets.length - 1;
  }, [activeKey, geometry, seriesBuckets]);

  const activeBucket = activeIdx >= 0 ? seriesBuckets[activeIdx] : null;
  const selX = activeIdx >= 0 && geometry ? geometry.xAt(activeIdx) : null;
  const colStep = seriesBuckets.length > 1 ? PLOT_W / (seriesBuckets.length - 1) : PLOT_W;

  return (
    <svg
      id="rnk-chart"
      viewBox={`0 0 ${CHART_W} ${CHART_H}`}
      role="img"
      aria-label="Empire points trajectory and multi-horizon forecast chart"
      onMouseLeave={() => setHoveredKey(null)}
    >
      {!geometry ? (
        <>
          {[0.25, 0.5, 0.75].map((frac) => {
            const y = (PAD_T + PLOT_H * frac).toFixed(1);
            return (
              <line
                key={frac}
                x1={String(PAD_L)}
                x2={String(CHART_W - PAD_R)}
                y1={y}
                y2={y}
                stroke="var(--line-dim)"
                strokeDasharray="3 3"
              />
            );
          })}
          <text
            x={String(CHART_W / 2)}
            y={String(CHART_H / 2)}
            textAnchor="middle"
            fill="var(--ink-muted)"
            fontSize="12"
          >
            Collecting empire observations for trajectory forecast...
          </text>
        </>
      ) : (
        <>
          {/* Future forecast background zone */}
          {geometry.todayX !== null && geometry.todayX < PAD_L + PLOT_W && (
            <rect
              x={geometry.todayX.toFixed(1)}
              y={String(PAD_T)}
              width={Math.max(0, PAD_L + PLOT_W - geometry.todayX).toFixed(1)}
              height={String(PLOT_H)}
              fill="var(--cyan)"
              fillOpacity="0.045"
            />
          )}

          {/* Horizontal gridlines & Y-axis labels */}
          {geometry.yTicks.map((tick, idx) => (
            <g key={idx}>
              <line
                x1={String(PAD_L)}
                x2={String(CHART_W - PAD_R)}
                y1={tick.y.toFixed(1)}
                y2={tick.y.toFixed(1)}
                stroke="var(--line-dim)"
                strokeDasharray="3 3"
              />
              <text
                x={String(PAD_L - 8)}
                y={(tick.y + 4).toFixed(1)}
                textAnchor="end"
                fill="var(--ink-muted)"
                fontSize="12"
              >
                {tick.label}
              </text>
            </g>
          ))}

          {/* Attack Zone threshold reference lines */}
          {geometry.azLines.map((az) => (
            <g key={az.zone}>
              <line
                x1={String(PAD_L)}
                x2={String(CHART_W - PAD_R)}
                y1={az.y.toFixed(1)}
                y2={az.y.toFixed(1)}
                stroke="var(--line-mid)"
                strokeDasharray="2 5"
              />
              <text
                x={String(CHART_W - PAD_R - 4)}
                y={(az.y - 5).toFixed(1)}
                textAnchor="end"
                fill="var(--ink-muted)"
                fontSize="12"
              >
                {az.label}
              </text>
            </g>
          ))}

          {/* TODAY anchor vertical line */}
          {geometry.todayX !== null && (
            <g>
              <line
                x1={geometry.todayX.toFixed(1)}
                x2={geometry.todayX.toFixed(1)}
                y1={String(PAD_T)}
                y2={String(PAD_T + PLOT_H)}
                stroke="var(--line-mid)"
                strokeDasharray="4 4"
              />
              <text
                x={geometry.todayX.toFixed(1)}
                y={String(PAD_T - 8)}
                textAnchor="middle"
                fill="var(--ivory)"
                fontSize="12"
                fontWeight="700"
              >
                TODAY
              </text>
            </g>
          )}

          {/* Shaded band between Steady & Compound projections */}
          {geometry.bandPolygon && (
            <polygon points={geometry.bandPolygon} fill="var(--cyan)" fillOpacity="0.11" />
          )}

          {/* Steady linear pace forecast curve */}
          {geometry.steadyPts.length >= 2 && (
            <polyline
              fill="none"
              stroke="var(--amber)"
              strokeWidth="2"
              strokeDasharray="2 5"
              strokeLinecap="round"
              points={geometry.steadyPts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ")}
            />
          )}

          {/* Compound speed-aware forecast curve */}
          {geometry.compoundPts.length >= 2 && (
            <polyline
              fill="none"
              stroke="var(--cyan)"
              strokeWidth="2.5"
              strokeDasharray="7 4"
              points={geometry.compoundPts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ")}
            />
          )}

          {/* Observed Actual history curve */}
          {geometry.actualPts.length >= 2 && (
            <polyline
              fill="none"
              stroke="var(--mint)"
              strokeWidth="2.75"
              points={geometry.actualPts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ")}
            />
          )}

          {/* Discrete markers for observed samples when compact */}
          {geometry.actualPts.length <= 40 &&
            geometry.actualPts.map((p) => (
              <circle
                key={`act-${p.idx}`}
                cx={p.x.toFixed(1)}
                cy={p.y.toFixed(1)}
                r={p.idx === geometry.todayIdx ? "4.5" : "2.5"}
                fill={p.idx === geometry.todayIdx ? "var(--ivory)" : "var(--mint)"}
              />
            ))}

          {/* X-axis baseline & period ticks */}
          <line
            x1={String(PAD_L)}
            x2={String(CHART_W - PAD_R)}
            y1={String(PAD_T + PLOT_H)}
            y2={String(PAD_T + PLOT_H)}
            stroke="var(--line-mid)"
          />
          {geometry.xTicks.map((tick, idx) => (
            <text
              key={idx}
              x={tick.x.toFixed(1)}
              y={String(CHART_H - 12)}
              textAnchor="middle"
              fill={tick.isCurrent ? "var(--mint)" : "var(--ink-muted)"}
              fontSize="12"
              fontWeight={tick.isCurrent ? "700" : "400"}
            >
              {tick.label}
            </text>
          ))}

          {/* Selected / hovered seek crosshair & active markers */}
          {selX !== null && activeBucket && (
            <g className="rnk-crosshair">
              <line
                x1={selX.toFixed(1)}
                x2={selX.toFixed(1)}
                y1={String(PAD_T)}
                y2={String(PAD_T + PLOT_H)}
                stroke="var(--ivory)"
                strokeWidth="1.25"
                strokeDasharray="3 3"
              />
              {activeBucket.kind !== "future" &&
                activeBucket.actual_points !== null &&
                Number.isFinite(activeBucket.actual_points) && (
                  <circle
                    cx={selX.toFixed(1)}
                    cy={geometry.yAt(activeBucket.actual_points).toFixed(1)}
                    r="5.5"
                    fill="var(--mint)"
                    stroke="var(--bg-inset)"
                    strokeWidth="2"
                  />
                )}
              {showCompound &&
                activeBucket.kind !== "past" &&
                activeBucket.compound_points !== null &&
                Number.isFinite(activeBucket.compound_points) && (
                  <circle
                    cx={selX.toFixed(1)}
                    cy={geometry.yAt(activeBucket.compound_points).toFixed(1)}
                    r="5.5"
                    fill="var(--cyan)"
                    stroke="var(--bg-inset)"
                    strokeWidth="2"
                  />
                )}
              {showSteady &&
                activeBucket.kind !== "past" &&
                activeBucket.steady_points !== null &&
                Number.isFinite(activeBucket.steady_points) && (
                  <circle
                    cx={selX.toFixed(1)}
                    cy={geometry.yAt(activeBucket.steady_points).toFixed(1)}
                    r="5"
                    fill="var(--amber)"
                    stroke="var(--bg-inset)"
                    strokeWidth="2"
                  />
                )}
            </g>
          )}

          {/* Transparent interactive bucket hit columns for click & hover seeking */}
          <g>
            {seriesBuckets.map((b, idx) => {
              const cx = geometry.xAt(idx);
              const left = Math.max(PAD_L, idx === 0 ? PAD_L : cx - colStep / 2);
              const right = Math.min(
                PAD_L + PLOT_W,
                idx === seriesBuckets.length - 1 ? PAD_L + PLOT_W : cx + colStep / 2
              );
              const w = Math.max(2, right - left);
              return (
                <rect
                  key={b.key}
                  data-bucket-key={b.key}
                  x={left.toFixed(1)}
                  y={String(PAD_T)}
                  width={w.toFixed(1)}
                  height={String(PLOT_H)}
                  fill="transparent"
                  style={{ cursor: onSelectBucket ? "pointer" : "default" }}
                  onMouseEnter={() => setHoveredKey(b.key)}
                  onClick={() => onSelectBucket?.(b.key)}
                />
              );
            })}
          </g>
        </>
      )}
    </svg>
  );
};

export default RankTrajectorySvg;
