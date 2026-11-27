import React from "react";
import type { ResearchQueueItemData, UrplasmaStatusData } from "../../types/api";
import { fmtHms, fmtInt } from "../../utils/formatters";

export interface ResearchQueuePanelProps {
  queue: ResearchQueueItemData[];
  urplasma?: UrplasmaStatusData | null;
}

function fmtCost(cost?: ResearchQueueItemData["cost"]): string {
  if (!cost) return "0";
  const parts: string[] = [];
  if (cost.pig_iron) parts.push(`P ${fmtInt(cost.pig_iron)}`);
  if (cost.metal) parts.push(`M ${fmtInt(cost.metal)}`);
  if (cost.kryptonite) parts.push(`K ${fmtInt(cost.kryptonite)}`);
  if (cost.spice) parts.push(`S ${fmtInt(cost.spice)}`);
  return parts.length > 0 ? parts.join(" · ") : "0 res";
}

export const ResearchQueuePanel: React.FC<ResearchQueuePanelProps> = ({ queue, urplasma }) => {
  const realPct = urplasma?.realized_share != null ? `${Math.round(urplasma.realized_share * 100)}%` : "—";
  const tgtPct = urplasma?.target_share != null ? `${Math.round(urplasma.target_share * 100)}%` : "30%";
  const uniBal = urplasma?.balance != null ? `${fmtInt(urplasma.balance)} UP` : "—";
  const globBal = urplasma?.global_balance != null ? `${fmtInt(urplasma.global_balance)} UP` : "—";

  return (
    <div className="panel-section" id="research-planner-queue">
      <div className="dash-latest-gate tabular" id="research-planner-ledger">
        <span className="dash-latest-gate-tag">LAB LEDGER</span>
        <span>
          uni {uniBal} · global {globBal} · {fmtInt(urplasma?.runs_completed ?? 0)} runs (+
          {fmtInt(urplasma?.urplasma_earned ?? 0)} UP) · share {realPct} / target {tgtPct}
          {urplasma?.lab_decision_line ? ` · ${urplasma.lab_decision_line}` : ""}
        </span>
      </div>
      {queue.length > 0 ? (
        <div className="table-wrap" style={{ marginTop: "0.5rem" }}>
          <table className="data-table tabular" id="research-queue-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Cls</th>
                <th>Research → Level</th>
                <th>Lab Time</th>
                <th>Cost</th>
                <th>State</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {queue.map((item) => (
                <tr key={`${item.position}-${item.research_key}-${item.target_level}`}>
                  <td>#{item.position}</td>
                  <td>{item.entry_class || "B"}</td>
                  <td>
                    {item.research_name} → Lv.{item.target_level}
                  </td>
                  <td>{fmtHms(Math.round(item.lab_seconds ?? 0))}</td>
                  <td>{fmtCost(item.cost)}</td>
                  <td>{item.state}</td>
                  <td>{item.reason || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  );
};
