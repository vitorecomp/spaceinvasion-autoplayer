import React from "react";
import type { DashboardPayload } from "../../types/api";
import { fmtInt } from "../../utils/formatters";
import {
  EVENT_TABS,
  computeDeadlineRemainingSeconds,
  computeLiveRemainingSeconds,
  findCalendarEntry,
  findSpacePassTasksForEvent,
  fmtCountdownOrDash,
  fmtTsWithAge,
  formatCalendarWindowText,
  formatOfferBoughtCell,
  formatOfferBoughtTitle,
  formatSpacePassTaskStatus,
  getEffectiveAdventCalendar,
  getEffectiveGoldShop,
  hasChristmasSignal,
  isForbiddenGoldOffer,
  partitionEventActionsAndQueues,
} from "./eventsHelpers";
import {
  EventFlightsSection,
  EventsBadge,
  EventsKpiCard,
  EventsProgressBar,
  SpacePassMilestonesCard,
} from "./EventsProgressBar";

export const TreasureChestsTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
  inspectingGoldShop: boolean;
  onInspectGoldShop: () => void;
}> = ({ dashboard, nowEpochSec, inspectingGoldShop, onInspectGoldShop }) => {
  const calEntry = findCalendarEntry(dashboard?.universe_status?.event_calendar, EVENT_TABS[0].slugs);
  const gold = getEffectiveGoldShop(dashboard);
  const spTasks = findSpacePassTasksForEvent(dashboard?.space_pass_status, ["chest", "treasure"]);
  const { activeQueues, plannedActions } = partitionEventActionsAndQueues(dashboard, "treasure_chests");

  const huntCount = gold?.treasure_hunt?.count ?? 0;
  const huntMax = gold?.treasure_hunt?.max ?? 0;
  const goldBal = gold?.gold_balance;
  const unopened = gold?.unopened_chests ?? 0;
  const batches = Array.isArray(gold?.loot_batches) ? gold!.loot_batches! : [];
  const offers = Array.isArray(gold?.offers) ? gold!.offers! : [];
  const totalGoldBought = offers.reduce(
    (sum, o) => sum + (isForbiddenGoldOffer(o) ? 0 : Math.max(0, o?.bought_count ?? 0)),
    0
  );
  const totalGoldSpent = offers.reduce(
    (sum, o) => sum + (isForbiddenGoldOffer(o) ? 0 : Math.max(0, o?.bought_gold ?? 0)),
    0
  );
  const isActive = Boolean(calEntry?.active || unopened > 0 || huntMax > 0);

  return (
    <div className="ev-tab-stack" id="events-pane-treasure_chests">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Treasure Chests &amp; Gold Shop</h3>
            <EventsBadge label={isActive ? "ACTIVE" : calEntry ? "UPCOMING" : "STANDBY"} tone={isActive ? "mint" : "muted"} />
            {calEntry?.boost ? <EventsBadge label="BOOST" tone="cyan" /> : null}
          </div>
          <div className="inline-actions">
            <span className="module-meta tabular">{formatCalendarWindowText(calEntry)}</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              id="btn-events-inspect-gold-shop"
              disabled={inspectingGoldShop}
              onClick={onInspectGoldShop}
            >
              {inspectingGoldShop ? "Inspecting..." : "Inspect Gold Shop"}
            </button>
          </div>
        </div>

        <EventsProgressBar
          label="Weekly Chest Hunt"
          done={huntCount}
          goal={huntMax}
          tone={isActive ? "mint" : "cyan"}
        />
      </section>

      <div className="ev-kpi-grid">
        <EventsKpiCard label="Unopened Chests" value={fmtInt(unopened)} tone={unopened > 0 ? "amber" : undefined} />
        <EventsKpiCard label="Gold Balance" value={goldBal != null ? fmtInt(goldBal) : "—"} />
        <EventsKpiCard
          label="Loot Batches"
          value={batches.length > 0 ? batches.join(", ") : "—"}
        />
        <EventsKpiCard
          label="Event Flights"
          value={`${activeQueues.length} / ${plannedActions.length}`}
          sub="in-flight / planned"
        />
        <EventsKpiCard
          label="Last Shop Sync"
          value={fmtTsWithAge(gold?.shop_last_seen_ts, nowEpochSec)}
        />
      </div>

      {gold?.last_error ? (
        <div className="ev-alert-box tabular">Last Gold Shop notice: {gold.last_error}</div>
      ) : null}

      <SpacePassMilestonesCard title="Space Pass Treasure Chests Milestone" tasks={spTasks} />

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Gold Market Offers</h3>
          <span className="module-meta tabular">
            {totalGoldBought > 0
              ? `${offers.length} offer(s) · ${fmtInt(totalGoldBought)} bought (${fmtInt(totalGoldSpent)} Gold)`
              : `${offers.length} offer(s)`}
          </span>
        </div>
        {offers.length === 0 ? (
          <p className="muted">No Gold Market offers cached yet. Click Inspect Gold Shop to refresh.</p>
        ) : (
          <div className="table-wrap">
            <table className="data-table tabular" id="events-gold-offers-table">
              <thead>
                <tr>
                  <th>Name</th>
                  <th className="col-right">Gold Cost</th>
                  <th className="col-right">Affordable</th>
                  <th className="col-right">Bought</th>
                  <th>Policy</th>
                </tr>
              </thead>
              <tbody>
                {offers.map((offer, idx) => {
                  const forbidden = isForbiddenGoldOffer(offer);
                  const cost = Math.max(0, offer.cost ?? 0);
                  const affordable =
                    goldBal != null && cost > 0 ? Math.floor(goldBal / cost) : null;
                  const bCount = forbidden ? 0 : offer.bought_count;
                  const bOrders = forbidden ? 0 : offer.bought_orders;
                  const bGold = forbidden ? 0 : offer.bought_gold;
                  return (
                    <tr key={`${offer.idx ?? idx}-${offer.name}`}>
                      <td>{offer.name || "—"}</td>
                      <td className="col-right">{fmtInt(cost)}</td>
                      <td className="col-right">{affordable != null ? fmtInt(affordable) : "—"}</td>
                      <td
                        className="col-right"
                        title={formatOfferBoughtTitle(bCount, bOrders, bGold, "Gold", { forbidden })}
                      >
                        {formatOfferBoughtCell(bCount, bOrders, { forbidden })}
                      </td>
                      <td>
                        {forbidden ? (
                          <EventsBadge label="FORBIDDEN" tone="red" />
                        ) : (
                          <EventsBadge label="ALLOWED" tone="mint" />
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <EventFlightsSection
        title="Event Flights Queue"
        activeQueues={activeQueues}
        plannedActions={plannedActions}
        nowEpochSec={nowEpochSec}
        emptyText="No active or queued Event Flights."
      />
    </div>
  );
};

export const ChristmasTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const xmas = dashboard?.christmas_event;
  const green = xmas?.gifts?.green ?? 0;
  const blue = xmas?.gifts?.blue ?? 0;
  const yellow = xmas?.gifts?.yellow ?? 0;
  const red = xmas?.gifts?.red ?? 0;
  const totalGifts = green + blue + yellow + red;

  const gom = xmas?.gift_o_mat;
  const gomState = String(gom?.state || "unknown").toLowerCase();
  const readyCountdown = computeDeadlineRemainingSeconds(gom?.ready_ts, nowEpochSec);
  const gomRem =
    readyCountdown !== null && readyCountdown > 0
      ? readyCountdown
      : gomState === "running"
        ? Math.max(0, Math.round(gom?.remaining_seconds ?? 0))
        : null;
  const fasterRem = computeDeadlineRemainingSeconds(xmas?.faster_flights_until_ts, nowEpochSec);
  const farmerRem = computeDeadlineRemainingSeconds(xmas?.inactive_farmer_until_ts, nowEpochSec);

  const th = xmas?.treasure_hunt;
  const gc = xmas?.global_collect;
  const offers = Array.isArray(xmas?.offers) ? xmas!.offers! : [];
  const totalXmasBought = offers.reduce(
    (sum, o) => sum + Math.max(0, o?.bought_count ?? 0),
    0
  );

  const giftStockForColor = (tierColor: string | undefined): number | null => {
    const c = String(tierColor || "").trim().toLowerCase();
    if (c === "green") return green;
    if (c === "blue") return blue;
    if (c === "yellow") return yellow;
    if (c === "red") return red;
    return null;
  };

  return (
    <div className="ev-tab-stack" id="events-pane-christmas">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Christmas Gift Stock &amp; Gift-O-Mat</h3>
            <EventsBadge
              label={hasChristmasSignal(xmas) ? "ACTIVE" : "INACTIVE"}
              tone={hasChristmasSignal(xmas) ? "mint" : "muted"}
            />
          </div>
          <span className="module-meta tabular">
            Gifts seen: {fmtTsWithAge(xmas?.gifts_seen_ts, nowEpochSec)}
          </span>
        </div>

        <div className="ev-kpi-grid">
          <EventsKpiCard label="Green Gifts" value={fmtInt(green)} tone="mint" />
          <EventsKpiCard label="Blue Gifts" value={fmtInt(blue)} tone="cyan" />
          <EventsKpiCard label="Yellow Gifts" value={fmtInt(yellow)} tone="amber" />
          <EventsKpiCard label="Red Gifts" value={fmtInt(red)} tone="red" />
          <EventsKpiCard label="Total Gifts" value={fmtInt(totalGifts)} />
        </div>
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Gift-O-Mat Status</h3>
            <EventsBadge
              label={gomState.toUpperCase()}
              tone={gomState === "ready" ? "mint" : gomState === "running" ? "cyan" : "muted"}
            />
          </div>
          <span className="module-meta tabular">
            Cycle: {gom?.selected_hours ?? xmas?.configured_hours ?? 2}h (cfg {xmas?.configured_hours ?? 2}h)
          </span>
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard label="Countdown" value={fmtCountdownOrDash(gomRem)} />
          <EventsKpiCard label="Runs Completed" value={fmtInt(gom?.runs_completed ?? 0)} />
          <EventsKpiCard
            label="Last Collected"
            value={fmtTsWithAge(gom?.last_collected_ts, nowEpochSec)}
            sub={gom?.last_reward_text || undefined}
          />
          <EventsKpiCard
            label="Active Buffs"
            value={
              [
                fasterRem ? `Flights ${fmtCountdownOrDash(fasterRem)}` : "",
                farmerRem ? `Farmer ${fmtCountdownOrDash(farmerRem)}` : "",
              ]
                .filter(Boolean)
                .join(" · ") || "None"
            }
          />
        </div>
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Weekly Santa-Flights &amp; Global Collect</h3>
          <span className="module-meta tabular">
            Shop seen: {fmtTsWithAge(xmas?.shop_last_seen_ts, nowEpochSec)}
          </span>
        </div>
        <div className="ev-task-stack">
          <EventsProgressBar
            label="Santa-Flight Weekly Progress"
            done={th?.weekly_count ?? 0}
            goal={th?.weekly_max ?? 0}
            tone="mint"
          />
          <EventsProgressBar
            label={`Global Collect${gc?.target_name ? ` — ${gc.target_name}` : ""}`}
            done={gc?.already_collected ?? 0}
            goal={gc?.max_amount ?? 0}
            tone="cyan"
          />
        </div>
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Christmas Shop Offers</h3>
          <span className="module-meta tabular">
            {totalXmasBought > 0
              ? `${offers.length} offer(s) · ${fmtInt(totalXmasBought)} bought`
              : `${offers.length} offer(s)`}
          </span>
        </div>
        {offers.length === 0 ? (
          <p className="muted">No Christmas Event Shop offers loaded yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="data-table tabular" id="events-xmas-offers-table">
              <thead>
                <tr>
                  <th>Tier / Color</th>
                  <th>Offer</th>
                  <th className="col-right">Cost</th>
                  <th className="col-right">Affordable / Stock</th>
                  <th className="col-right">Bought</th>
                </tr>
              </thead>
              <tbody>
                {offers.map((offer, idx) => {
                  const color = String(offer.tier_color || "").trim();
                  const stock = giftStockForColor(color);
                  const cost = Math.max(0, offer.cost ?? 0);
                  const afford = stock !== null && cost > 0 ? Math.floor(stock / cost) : null;
                  const tone =
                    color.toLowerCase() === "red"
                      ? "red"
                      : color.toLowerCase() === "yellow"
                        ? "amber"
                        : color.toLowerCase() === "blue"
                          ? "cyan"
                          : "mint";
                  const costUnit = color ? `${color.toLowerCase()} gift(s)` : "gift(s)";
                  return (
                    <tr key={`${offer.idx ?? idx}-${offer.name}`}>
                      <td>
                        <EventsBadge
                          label={color ? `T${offer.tier ?? "?"} ${color.toUpperCase()}` : `T${offer.tier ?? "?"}`}
                          tone={tone}
                        />
                      </td>
                      <td>{offer.name || "—"}</td>
                      <td className="col-right">{fmtInt(cost)}</td>
                      <td className="col-right">
                        {afford !== null && stock !== null
                          ? `${fmtInt(afford)} (${fmtInt(stock)} stock)`
                          : "—"}
                      </td>
                      <td
                        className="col-right"
                        title={formatOfferBoughtTitle(
                          offer.bought_count,
                          offer.bought_orders,
                          offer.bought_cost,
                          costUnit
                        )}
                      >
                        {formatOfferBoughtCell(offer.bought_count, offer.bought_orders)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
};

export const AdventTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const adv = getEffectiveAdventCalendar(dashboard);
  const openedSet = new Set(Array.isArray(adv?.opened_doors) ? adv!.opened_doors! : []);
  const openableSet = new Set(Array.isArray(adv?.openable_doors) ? adv!.openable_doors! : []);
  const doors = Array.from({ length: 24 }, (_, idx) => idx + 1);

  return (
    <div className="ev-tab-stack" id="events-pane-advent">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Advent Calendar (Doors 1–24)</h3>
            <EventsBadge
              label={adv?.due ? "DOOR DUE" : adv?.calendar_present ? "PRESENT" : "STANDBY"}
              tone={adv?.due ? "amber" : adv?.calendar_present ? "mint" : "muted"}
            />
          </div>
          <span className="module-meta tabular">
            Seen: {fmtTsWithAge(adv?.last_seen_ts, nowEpochSec)}
          </span>
        </div>

        <EventsProgressBar
          label="Overall Door Progress"
          done={openedSet.size}
          goal={24}
          unit="doors"
          tone="mint"
        />

        <div className="ev-door-grid" id="events-advent-door-grid">
          {doors.map((door) => {
            const isOpen = openedSet.has(door);
            const isReady = !isOpen && (openableSet.has(door) || adv?.pending_door === door);
            const cls = isOpen ? "is-open" : isReady ? "is-ready" : "is-locked";
            const statusLabel = isOpen ? "OPEN" : isReady ? "READY" : "LOCKED";
            return (
              <div className={`ev-door-cell ${cls} tabular`} key={door} data-advent-door={door}>
                <span className="ev-door-num">#{door}</span>
                <span className="ev-door-state">{statusLabel}</span>
              </div>
            );
          })}
        </div>
      </section>

      <section className="ev-card">
        <div className="ev-card-head">
          <h3>Status &amp; Latest Reward</h3>
          <EventsBadge label={adv?.enabled !== false ? "AUTO OPEN ON" : "AUTO OPEN OFF"} tone={adv?.enabled !== false ? "cyan" : "muted"} />
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard label="Calendar Present" value={adv?.calendar_present ? "Yes" : "No"} />
          <EventsKpiCard label="Pending Door" value={adv?.pending_door != null ? `#${adv.pending_door}` : "None"} />
          <EventsKpiCard
            label="Daily Login Bonus"
            value={adv?.daily_login_bonus_present ? "Unclaimed" : "Clear"}
            tone={adv?.daily_login_bonus_present ? "amber" : "mint"}
          />
          <EventsKpiCard
            label="Last Opened"
            value={adv?.last_opened_door != null ? `Door #${adv.last_opened_door}` : "—"}
            sub={
              [adv?.last_opened_day, adv?.last_target_coords].filter(Boolean).join(" · ") || undefined
            }
          />
        </div>
        {adv?.last_reward_text ? (
          <p className="ev-note-line tabular">Last reward: {adv.last_reward_text}</p>
        ) : null}
        {adv?.last_error ? (
          <div className="ev-alert-box tabular">Last Advent error: {adv.last_error}</div>
        ) : null}
      </section>
    </div>
  );
};

export const SpacePassTab: React.FC<{
  dashboard: DashboardPayload | null | undefined;
  nowEpochSec: number;
}> = ({ dashboard, nowEpochSec }) => {
  const sp = dashboard?.space_pass_status;
  const tasks = Array.isArray(sp?.tasks) ? sp!.tasks! : [];
  const remSec = computeLiveRemainingSeconds(sp?.read_ts, sp?.runtime?.seconds, nowEpochSec);
  const completedCount = tasks.filter((t) => {
    const label = formatSpacePassTaskStatus(t).label;
    return label === "DONE" || label === "CLAIMED";
  }).length;
  const claimHold = sp?.claim_hold;

  return (
    <div className="ev-tab-stack" id="events-pane-space_pass">
      <section className="ev-card">
        <div className="ev-card-head">
          <div className="ev-head-left">
            <h3>Space Pass Season Overview</h3>
            <EventsBadge label={sp?.due ? "CHECK DUE" : "SYNCED"} tone={sp?.due ? "amber" : "mint"} />
          </div>
          <span className="module-meta tabular">Read day: {sp?.read_day || "—"}</span>
        </div>
        <div className="ev-kpi-grid">
          <EventsKpiCard
            label="Season Countdown"
            value={remSec !== null ? fmtCountdownOrDash(remSec) : sp?.runtime?.text || "—"}
            sub={sp?.runtime?.text || undefined}
          />
          <EventsKpiCard
            label="Completed Tasks"
            value={`${completedCount}/${tasks.length}`}
            tone={completedCount > 0 ? "mint" : undefined}
          />
          <EventsKpiCard label="Claimed Rewards" value={fmtInt(sp?.claimed_keys?.length ?? 0)} />
          <EventsKpiCard label="Last Sync" value={fmtTsWithAge(sp?.read_ts, nowEpochSec)} />
        </div>
      </section>

      {claimHold ? (
        <section className="ev-card ev-card-warn">
          <div className="ev-card-head">
            <div className="ev-head-left">
              <h3>Space Pass Claim Hold Notice</h3>
              <EventsBadge label={claimHold.held ? "HOLD ACTIVE" : "READY TO CLAIM"} tone={claimHold.held ? "amber" : "mint"} />
            </div>
            {claimHold.latest_claim_utc ? (
              <span className="module-meta tabular">Latest UTC: {claimHold.latest_claim_utc}</span>
            ) : null}
          </div>
          <p className="ev-note-line tabular">
            {claimHold.task_name ? `${claimHold.task_name} (${claimHold.period || ""}): ` : ""}
            {claimHold.dashboard_line || claimHold.reason || "Evaluated claim timing."}
          </p>
        </section>
      ) : null}

      <SpacePassMilestonesCard
        title="All Space Pass Tasks"
        tasks={tasks}
        emptyMessage="No Space Pass tasks cached yet."
      />
    </div>
  );
};
