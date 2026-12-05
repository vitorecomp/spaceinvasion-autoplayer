"""Daily toplist snapshot and long-window own pace mixin for `RuntimeDatabaseGateway`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.core import catalog as game_data
from backend.core.rank_watch import ToplistSample
from backend.db.queries import query_rank_history_daily, query_rank_watch_own_window, query_toplist_watch_rows
from backend.db.repos import ToplistEntryInput
from backend.runtime.bridge._db_gateway_common import _clean_str, _GatewayCore, _safe_int


class _RankWatchGatewayMixin(_GatewayCore):
    """Append-only `internalToplist` snapshot ledger and long-horizon own rank pace queries."""

    def record_toplist_snapshot(
        self,
        entries: Sequence[Mapping[str, object] | ToplistEntryInput],
        *,
        day_utc: str | None = None,
        page_place: int = 0,
        point_type: str = "1",
        ts: float | None = None,
    ) -> int:
        """Append parsed `internalToplist` rows; never raises on a database fault."""
        typed: list[ToplistEntryInput] = []
        for item in entries:
            if isinstance(item, ToplistEntryInput):
                typed.append(item)
                continue
            rk = _safe_int(item.get("rank"), 0)
            pts = _safe_int(item.get("points"), -1)
            nm = _clean_str(item.get("name"), 160).strip()
            al = _clean_str(item.get("alliance"), 96).strip()
            if rk > 0 and pts >= 0 and nm:
                typed.append(ToplistEntryInput(rank=rk, name=nm, alliance=al, points=pts))
        if not typed:
            return 0
        inserted = self._store.try_record_toplist_entries(
            typed, day_utc=day_utc, page_place=page_place, point_type=point_type, ts=ts
        )
        if inserted > 0:
            self._bump_change()
        return inserted

    def get_toplist_latest_day_utc(self, *, point_type: str = "1") -> str:
        """Return newest UTC calendar day string (`YYYY-MM-DD`) present in `toplist_snapshots`."""
        with self._store.repositories() as repos:
            return repos.toplist.latest_day_utc(point_type=point_type)

    def get_toplist_watch_samples(
        self,
        *,
        point_type: str = "1",
        window_days: int = 15,
        now_ts: float | None = None,
    ) -> list[ToplistSample]:
        """Return chronological `ToplistSample` rows within `window_days` UTC."""
        with self._read_session() as session:
            rows = query_toplist_watch_rows(session, point_type=point_type, window_days=window_days, now_ts=now_ts)
        return [
            ToplistSample(
                ts=r.ts,
                day_utc=r.day_utc,
                rank=r.rank,
                name=_clean_str(r.name, 160),
                alliance=_clean_str(r.alliance, 96),
                points=game_data.cap_json_int(r.points),
            )
            for r in rows
        ]

    def get_rank_watch_own_window(
        self,
        *,
        window_days: int = 15,
        now_ts: float | None = None,
    ) -> list[dict[str, object]]:
        """Return earliest & latest `rank_snapshots` samples with `server_points` in window."""
        with self._read_session() as session:
            rows = query_rank_watch_own_window(session, window_days=window_days, now_ts=now_ts)
        return [
            {
                "ts": r.ts,
                "server_points": game_data.cap_json_int(r.server_points) if r.server_points is not None else None,
                "server_rank": game_data.cap_json_int(r.server_rank) if r.server_rank is not None else None,
                "estimated_points": r.estimated_points,
            }
            for r in rows
        ]

    def get_rank_history_daily(
        self,
        *,
        universe_id: int | None = None,
        limit_days: int = 1095,
    ) -> list[dict[str, object]]:
        """Return one latest `rank_snapshots` dict per UTC day (oldest first, capped to `limit_days`)."""
        with self._read_session() as session:
            rows = query_rank_history_daily(session, universe_id=universe_id, limit_days=limit_days)
        out: list[dict[str, object]] = []
        for row in rows:
            sp = row["server_points"]
            sr = row["server_rank"]
            pl = row["planets"]
            out.append(
                {
                    "day_utc": str(row["day_utc"]),
                    "ts": row["ts"],
                    "server_points": game_data.cap_json_int(sp) if isinstance(sp, int) else None,
                    "server_rank": game_data.cap_json_int(sr) if isinstance(sr, int) else None,
                    "estimated_points": row["estimated_points"],
                    "pts_per_hr": row["pts_per_hr"],
                    "spice_value": row["spice_value"],
                    "planets": game_data.cap_json_int(pl) if isinstance(pl, int) else 0,
                }
            )
        return out


__all__ = ["_RankWatchGatewayMixin"]
