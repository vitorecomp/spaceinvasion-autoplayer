import React, { useEffect, useMemo, useRef, useState } from "react";
import { fmtShortDateTime } from "../../utils/formatters";
import {
  drawHourlyProductionModalChart,
  drawLootRecycleModalChart,
  fmtBucketClock,
} from "./scannerHudModalCharts";
import {
  fmtCompactLocal,
  fmtIntLocal,
  type HourlyProdSummary,
  type LootRecycleSummary,
} from "./scannerHudTelemetry";

export type ScannerHudModalKind = "production" | "loot";

export interface ScannerHudChartModalProps {
  kind: ScannerHudModalKind;
  hourlyProdData: HourlyProdSummary;
  lootRecycleData: LootRecycleSummary;
  onClose: () => void;
}

export const ScannerHudChartModal: React.FC<ScannerHudChartModalProps> = ({
  kind,
  hourlyProdData,
  lootRecycleData,
  onClose,
}) => {
  const [showBreakdown, setShowBreakdown] = useState(true);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const layoutRef = useRef({ padL: 68, padR: 20, plotW: 600 });

  useEffect(() => {
    setHoverIndex(null);
  }, [kind]);

  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  const prodSeries = hourlyProdData.series;
  const lootBuckets = useMemo(
    () => (lootRecycleData.buckets.length > 0 ? lootRecycleData.buckets.slice(-48) : []),
    [lootRecycleData.buckets]
  );

  useEffect(() => {
    const draw = () => {
      if (kind === "production") {
        layoutRef.current = drawHourlyProductionModalChart(canvasRef.current, prodSeries, {
          showBreakdown,
          hoverIndex,
        });
      } else {
        layoutRef.current = drawLootRecycleModalChart(canvasRef.current, lootBuckets, {
          hoverIndex,
        });
      }
    };
    draw();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => draw());
    if (canvasRef.current) ro.observe(canvasRef.current);
    return () => ro.disconnect();
  }, [hoverIndex, kind, lootBuckets, prodSeries, showBreakdown]);

  const handleCanvasMouseMove = (ev: React.MouseEvent<HTMLCanvasElement>) => {
    const el = canvasRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const { padL, plotW } = layoutRef.current;
    const relX = ev.clientX - rect.left - padL;
    const count = kind === "production" ? prodSeries.length : lootBuckets.length;
    if (count === 0 || plotW <= 0) {
      setHoverIndex(null);
      return;
    }
    const clamped = Math.max(0, Math.min(plotW, relX));
    const idx =
      kind === "production"
        ? count === 1
          ? 0
          : Math.round((clamped / plotW) * (count - 1))
        : Math.min(count - 1, Math.floor((clamped / plotW) * count));
    setHoverIndex(idx);
  };

  const prodStats = useMemo(() => {
    const latest = hourlyProdData.latest;
    const peak = prodSeries.reduce((m, p) => Math.max(m, p.total), latest.total);
    const step = Math.max(1, Math.floor(prodSeries.length / 40));
    const sampledRows = [...prodSeries]
      .reverse()
      .filter((_pt, idx) => idx === 0 || idx % step === 0)
      .slice(0, 40);
    return { latest, peak, sampledRows };
  }, [hourlyProdData.latest, prodSeries]);

  const lootStats = useMemo(() => {
    const peak = lootBuckets.reduce((m, b) => Math.max(m, b.total), 0);
    const avg = lootBuckets.length > 0 ? lootRecycleData.grandTotal / lootBuckets.length : 0;
    const rows = [...lootBuckets].reverse();
    return { peak, avg, rows };
  }, [lootBuckets, lootRecycleData.grandTotal]);

  const hoveredProd =
    kind === "production" && hoverIndex !== null ? (prodSeries[hoverIndex] ?? null) : null;
  const hoveredLoot =
    kind === "loot" && hoverIndex !== null ? (lootBuckets[hoverIndex] ?? null) : null;

  return (
    <div
      className="notif-modal-backdrop dash-telemetry-modal-backdrop"
      id={kind === "production" ? "gann-prod-modal" : "gann-loot-modal"}
      role="dialog"
      aria-modal="true"
      aria-labelledby="gann-chart-modal-title"
      onClick={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <div className="notif-modal-card dash-telemetry-modal-card">
        <div className="window-bar">
          <div className="window-title-group">
            <span className="module-code tabular">{kind === "production" ? "PRD" : "LOT"}</span>
            <h2 id="gann-chart-modal-title">
              {kind === "production" ? "Hourly Production History" : "Stolen & Recycled History"}
            </h2>
          </div>
          <div className="dash-telemetry-bar-actions">
            <span className="module-meta tabular">
              {kind === "production"
                ? `${fmtCompactLocal(prodStats.latest.total)} /h · ${prodSeries.length}m`
                : `${fmtCompactLocal(lootRecycleData.grandTotal)} · ${lootRecycleData.windowHours}h`}
            </span>
            <button
              type="button"
              className="btn btn-secondary btn-sm modal-close-btn"
              id="btn-gann-chart-modal-close"
              onClick={onClose}
            >
              Close
            </button>
          </div>
        </div>

        <div className="dash-telemetry-modal-body">
          {kind === "production" ? (
            <>
              <div className="gann-modal-kpi-grid">
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Current Total</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(prodStats.latest.total)} /h`}</strong>
                  <span className="kpi-sub tabular">{`Peak ${fmtCompactLocal(prodStats.peak)} /h · ${prodSeries.length} samples`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Pig Iron</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(prodStats.latest.pig)} /h`}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(prodStats.latest.pig))} /h`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Metal</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(prodStats.latest.met)} /h`}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(prodStats.latest.met))} /h`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Kryptonite</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(prodStats.latest.kry)} /h`}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(prodStats.latest.kry))} /h`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Spice</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(prodStats.latest.spi)} /h`}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(prodStats.latest.spi))} /h`}</span>
                </div>
              </div>

              <section className="dash-telemetry-modal-section">
                <div className="dash-attacks-toolbar">
                  <div className="gann-chart-modal-legend tabular">
                    <span className="gann-legend-item">
                      <span className="gann-legend-dot is-mint" /> Total
                    </span>
                    {showBreakdown ? (
                      <>
                        <span className="gann-legend-item">
                          <span className="gann-legend-dot is-pig" /> Pig Iron
                        </span>
                        <span className="gann-legend-item">
                          <span className="gann-legend-dot is-gold" /> Metal
                        </span>
                        <span className="gann-legend-item">
                          <span className="gann-legend-dot is-cyan" /> Kryptonite
                        </span>
                        <span className="gann-legend-item">
                          <span className="gann-legend-dot is-spice" /> Spice
                        </span>
                      </>
                    ) : null}
                  </div>
                  <div className="inline-actions">
                    <span className="module-meta tabular">
                      {hoveredProd
                        ? `${fmtBucketClock(hoveredProd.minuteBucket, true)} · Total ${fmtCompactLocal(hoveredProd.total)}/h (PI ${fmtCompactLocal(hoveredProd.pig)} · M ${fmtCompactLocal(hoveredProd.met)} · K ${fmtCompactLocal(hoveredProd.kry)} · S ${fmtCompactLocal(hoveredProd.spi)})`
                        : "Hover chart to inspect minute"}
                    </span>
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      id="btn-gann-prod-breakdown-toggle"
                      onClick={() => setShowBreakdown((v) => !v)}
                    >
                      {showBreakdown ? "Total Only" : "Show Breakdown"}
                    </button>
                  </div>
                </div>
                <div className="gann-modal-canvas-wrap">
                  <canvas
                    ref={canvasRef}
                    id="gann-prod-modal-chart"
                    className="gann-modal-canvas"
                    width={920}
                    height={340}
                    aria-label="Expanded hourly production chart"
                    onMouseMove={handleCanvasMouseMove}
                    onMouseLeave={() => setHoverIndex(null)}
                  />
                </div>
              </section>

              <section className="dash-telemetry-modal-section dash-attacks-table-section">
                <div className="dash-telemetry-section-head tabular">
                  <span>PRODUCTION SNAPSHOTS</span>
                  <span>{`${prodStats.sampledRows.length} shown of ${prodSeries.length}m`}</span>
                </div>
                <div className="table-wrap table-scroll dash-attacks-table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th>Time</th>
                        <th className="col-right">Total /h</th>
                        <th className="col-right">Pig Iron</th>
                        <th className="col-right">Metal</th>
                        <th className="col-right">Kryptonite</th>
                        <th className="col-right">Spice</th>
                      </tr>
                    </thead>
                    <tbody>
                      {prodStats.sampledRows.length === 0 ? (
                        <tr>
                          <td colSpan={6} className="empty-cell">
                            No hourly production samples recorded.
                          </td>
                        </tr>
                      ) : (
                        prodStats.sampledRows.map((pt, idx) => (
                          <tr key={`prod-${pt.minuteBucket}-${idx}`}>
                            <td className="tabular">{fmtShortDateTime(pt.minuteBucket)}</td>
                            <td className="col-right tabular">{fmtIntLocal(Math.round(pt.total))}</td>
                            <td className="col-right tabular">{fmtIntLocal(Math.round(pt.pig))}</td>
                            <td className="col-right tabular">{fmtIntLocal(Math.round(pt.met))}</td>
                            <td className="col-right tabular">{fmtIntLocal(Math.round(pt.kry))}</td>
                            <td className="col-right tabular">{fmtIntLocal(Math.round(pt.spi))}</td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </section>
            </>
          ) : (
            <>
              <div className="dash-attacks-kpi-grid">
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Grand Total</span>
                  <strong className="kpi-value tabular">{fmtCompactLocal(lootRecycleData.grandTotal)}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(lootRecycleData.grandTotal))} over ${lootRecycleData.windowHours}h`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Stolen (Raids)</span>
                  <strong className="kpi-value tabular">{fmtCompactLocal(lootRecycleData.totalStolen)}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(lootRecycleData.totalStolen))} resources`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Recycled (Debris)</span>
                  <strong className="kpi-value tabular">{fmtCompactLocal(lootRecycleData.totalRecycled)}</strong>
                  <span className="kpi-sub tabular">{`${fmtIntLocal(Math.round(lootRecycleData.totalRecycled))} resources`}</span>
                </div>
                <div className="dash-attacks-kpi-card">
                  <span className="kpi-label tabular">Peak / Avg Hour</span>
                  <strong className="kpi-value tabular">{`${fmtCompactLocal(lootStats.peak)} /h`}</strong>
                  <span className="kpi-sub tabular">{`Avg ${fmtCompactLocal(lootStats.avg)} /h`}</span>
                </div>
              </div>

              <section className="dash-telemetry-modal-section">
                <div className="dash-attacks-toolbar">
                  <div className="gann-chart-modal-legend tabular">
                    <span className="gann-legend-item">
                      <span className="gann-legend-dot is-gold" /> Stolen (Raids)
                    </span>
                    <span className="gann-legend-item">
                      <span className="gann-legend-dot is-cyan" /> Recycled (Debris)
                    </span>
                  </div>
                  <span className="module-meta tabular">
                    {hoveredLoot
                      ? `${fmtShortDateTime(hoveredLoot.hourBucket)} · Stolen ${fmtCompactLocal(hoveredLoot.stolen)} · Recycled ${fmtCompactLocal(hoveredLoot.recycled)} · Total ${fmtCompactLocal(hoveredLoot.total)}`
                      : "Hover bar to inspect hour"}
                  </span>
                </div>
                <div className="gann-modal-canvas-wrap">
                  <canvas
                    ref={canvasRef}
                    id="gann-loot-modal-chart"
                    className="gann-modal-canvas"
                    width={920}
                    height={340}
                    aria-label="Expanded stolen and recycled chart"
                    onMouseMove={handleCanvasMouseMove}
                    onMouseLeave={() => setHoverIndex(null)}
                  />
                </div>
              </section>

              <section className="dash-telemetry-modal-section dash-attacks-table-section">
                <div className="dash-telemetry-section-head tabular">
                  <span>HOURLY LOOT &amp; RECYCLE BUCKETS</span>
                  <span>{`${lootStats.rows.length} hours`}</span>
                </div>
                <div className="table-wrap table-scroll dash-attacks-table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th>Hour</th>
                        <th className="col-right">Stolen</th>
                        <th className="col-right">Recycled</th>
                        <th className="col-right">Total</th>
                        <th className="col-right">Stolen Share</th>
                      </tr>
                    </thead>
                    <tbody>
                      {lootStats.rows.length === 0 ? (
                        <tr>
                          <td colSpan={5} className="empty-cell">
                            No hourly loot or recycle buckets recorded.
                          </td>
                        </tr>
                      ) : (
                        lootStats.rows.map((b, idx) => {
                          const share =
                            b.total > 0 ? `${Math.round((b.stolen / b.total) * 100)}%` : "—";
                          return (
                            <tr key={`loot-${b.hourBucket}-${idx}`}>
                              <td className="tabular">{fmtShortDateTime(b.hourBucket)}</td>
                              <td className="col-right tabular">{fmtIntLocal(Math.round(b.stolen))}</td>
                              <td className="col-right tabular">{fmtIntLocal(Math.round(b.recycled))}</td>
                              <td className="col-right tabular">{fmtIntLocal(Math.round(b.total))}</td>
                              <td className="col-right tabular">{share}</td>
                            </tr>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
