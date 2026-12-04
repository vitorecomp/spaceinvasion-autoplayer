import React from "react";
import type { ResearchQueueItemData, UrplasmaStatusData } from "../../types/api";
import { fmtInt } from "../../utils/formatters";
import { ResearchQueueTable } from "./ResearchQueueTable";

export interface ResearchQueuePanelProps {
  queue: ResearchQueueItemData[];
  urplasma?: UrplasmaStatusData | null;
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
      <ResearchQueueTable
        queue={queue}
        tableId="research-queue-table"
        wrapClassName="table-wrap"
        wrapStyle={{ marginTop: "0.5rem" }}
      />
    </div>
  );
};
