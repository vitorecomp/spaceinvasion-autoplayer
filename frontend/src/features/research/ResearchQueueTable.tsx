import React from "react";
import type { ResearchQueueItemData } from "../../types/api";
import { fmtHms, fmtInt } from "../../utils/formatters";

export interface ResearchQueueTableProps {
  queue: ResearchQueueItemData[];
  tableId?: string;
  wrapClassName?: string;
  wrapStyle?: React.CSSProperties;
  emptyMessage?: string;
  emptyClassName?: string;
}

export function formatResearchQueueCost(cost?: ResearchQueueItemData["cost"]): string {
  if (!cost) return "0";
  const parts: string[] = [];
  if (cost.pig_iron) parts.push(`P ${fmtInt(cost.pig_iron)}`);
  if (cost.metal) parts.push(`M ${fmtInt(cost.metal)}`);
  if (cost.kryptonite) parts.push(`K ${fmtInt(cost.kryptonite)}`);
  if (cost.spice) parts.push(`S ${fmtInt(cost.spice)}`);
  return parts.length > 0 ? parts.join(" · ") : "0 res";
}

export const ResearchQueueTable: React.FC<ResearchQueueTableProps> = ({
  queue,
  tableId,
  wrapClassName = "table-wrap",
  wrapStyle,
  emptyMessage,
  emptyClassName = "muted",
}) => {
  if (queue.length === 0) {
    return emptyMessage ? <p className={emptyClassName}>{emptyMessage}</p> : null;
  }

  return (
    <div className={wrapClassName} style={wrapStyle}>
      <table className="data-table tabular rq-table" id={tableId}>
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
          {queue.map((item, idx) => {
            const isRunning = item.state === "running";
            return (
              <tr
                key={`${item.position ?? idx}-${item.research_key}-${item.target_level}`}
                className={isRunning ? "rq-row-running" : undefined}
                data-rq-state={item.state || undefined}
              >
                <td>#{item.position}</td>
                <td>{item.entry_class || "B"}</td>
                <td>
                  {item.research_name} → Lv.{item.target_level}
                </td>
                <td>{fmtHms(Math.round(item.lab_seconds ?? 0))}</td>
                <td>{formatResearchQueueCost(item.cost)}</td>
                <td>
                  <span className={isRunning ? "rq-state-running" : undefined}>{item.state}</span>
                </td>
                <td>{item.reason || "—"}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
};
