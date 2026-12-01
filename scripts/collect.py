#!/usr/bin/env python3
"""10분 간격 자동 수집·보정·채점 스크립트.

한국체육산업개발 공개 주소 2곳을 1회 호출해 site/live.json을 갱신한다.
- 실시간 주차현황(개방목록 게시 주소):
  https://www.ksponco.or.kr/online/main/parkingorsApi.do?apiKey=PARKING21803504
- 주간 주차 혼잡 예측:
  https://www.ksponco.or.kr/online/prediction/week.do

실행:
  python scripts/collect.py            # 실시간 1회 수집 + 집계 + 채점
  python scripts/collect.py --seed-only  # 외부 호출 없이 data.json 기준으로 live.json 초기화
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

KST = timezone(timedelta(hours=9))
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = BASE_DIR / "site" / "data.json"
LIVE_PATH = BASE_DIR / "site" / "live.json"

PARKING_URL = "https://www.ksponco.or.kr/online/main/parkingorsApi.do?apiKey=PARKING21803504"
WEEK_URL = "https://www.ksponco.or.kr/online/prediction/week.do"
MAX_SERIES_DAYS = 60
MAX_FAILURE_LOGS = 100


MIN_DAY_POINTS = 100  # 10분 수집 하루 144건 중 100건 이상인 날만 채점


def now_kst() -> datetime:
    return datetime.now(KST)


def fetch_json(url: str, timeout: int = 12) -> Any:
    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": "olpark-move-forecast/1.0",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def parse_parking_sum(payload: Any) -> int:
    if isinstance(payload, list) and payload:
        item = payload[0]
        if isinstance(item, dict) and "parking_sum" in item:
            val = int(item["parking_sum"])
            if val >= 0:
                return val
    if isinstance(payload, dict) and "parking_sum" in payload:
        val = int(payload["parking_sum"])
        if val >= 0:
            return val
    raise ValueError(f"예상하지 못한 주차 응답 형식: {type(payload).__name__}")


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def merge_daily_summary(
    existing_daily: dict[str, Any],
    series: list[dict[str, Any]],
) -> dict[str, Any]:
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in series:
        t = str(row.get("t", ""))
        v = row.get("v")
        if len(t) >= 16 and isinstance(v, (int, float)):
            by_day[t[:10]].append({"t": t, "v": int(v)})

    daily = dict(existing_daily)
    for ds, rows in sorted(by_day.items()):
        rows.sort(key=lambda r: r["t"])
        vals = [r["v"] for r in rows]
        dawn_vals = [r["v"] for r in rows if 3 <= int(r["t"][11:13]) <= 5]
        # 새벽 10분 칸이 10개 이상 모인 날만 바탕값으로 쓴다(1~2건으로 판정하지 않음)
        dawn_min = min(dawn_vals) if len(dawn_vals) >= 10 else None
        max_raw = max(vals)
        max_time = next(r["t"] for r in rows if r["v"] == max_raw)
        adj_max = max(0, max_raw - dawn_min) if dawn_min is not None else None
        daily[ds] = {
            "새벽최솟값": dawn_min,
            "새벽실측있음": dawn_min is not None,
            "새벽건수": len(dawn_vals),
            "최대원본값": max_raw,
            "최대시각": max_time,
            "바로잡은최대": adj_max,
            "수집건수": len(rows),
            "마지막시각": rows[-1]["t"],
            "마지막값": rows[-1]["v"],
        }
    return dict(sorted(daily.items()))


def collect_concert_dates(data: dict[str, Any]) -> set[str]:
    dates: set[str] = set()
    for rec in data.get("예보기록", {}).get("공연", []):
        for d in rec.get("날짜", []):
            dates.add(d)
    for show in data.get("다가오는공연", []):
        if any(skip in show.get("장소", "") for skip in ("우리금융", "뮤즈")):
            continue
        try:
            cur = date.fromisoformat(show["시작일"])
            end = date.fromisoformat(show["종료일"])
        except Exception:
            continue
        while cur <= end:
            dates.add(cur.isoformat())
            cur += timedelta(days=1)
    return dates


def overlapping_shows(ds: str, venue: str, data: dict[str, Any]) -> list[str]:
    """같은 날 다른 주요 공연장의 공연 목록(주차는 공원 전체 합계라 한 공연 몫으로 나눌 수 없다)."""
    out: list[str] = []
    for show in data.get("다가오는공연", []):
        place = show.get("장소", "")
        if venue in place or any(skip in place for skip in ("우리금융", "뮤즈")):
            continue
        if show.get("시작일", "") <= ds <= show.get("종료일", ""):
            out.append(f"{show.get('제목', '')} ({place})")
    return out


def month_weekday_baseline(
    perf_ds: str,
    daily: dict[str, Any],
    concert_dates: set[str],
    week_meta: dict[str, Any],
) -> tuple[int | None, str]:
    # 공연일 이전 28일만 비교일로 쓴다(나중에 모인 비교일로 지난 판정을 바꾸지 않음)
    start = (date.fromisoformat(perf_ds) - timedelta(days=28)).isoformat()
    peaks: list[int] = []
    for ds, info in daily.items():
        if not (start <= ds < perf_ds):
            continue
        if ds in concert_dates:
            continue
        if not info.get("새벽실측있음") or info.get("바로잡은최대") is None:
            continue
        if info.get("수집건수", 0) < MIN_DAY_POINTS:
            continue
        d_obj = date.fromisoformat(ds)
        if d_obj.weekday() >= 5:
            continue
        meta = week_meta.get(ds, {})
        if meta.get("isHoliday") or (meta.get("perfCount") or 0) > 0:
            continue
        peaks.append(int(info["바로잡은최대"]))

    if len(peaks) >= 3:
        return round(statistics.median(peaks)), f"공연 전 28일 중 공연 없는 평일 {len(peaks)}일 실측 기준"
    return None, f"비교일 부족({len(peaks)}/3일)"


def score_forecasts(
    data: dict[str, Any],
    daily: dict[str, Any],
    week_meta: dict[str, Any],
    today_str: str,
    prev_scored: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    prev_days = {r.get("공연"): r.get("일별결과", {}) for r in (prev_scored or [])}
    concert_dates = collect_concert_dates(data)
    records = data.get("예보기록", {}).get("공연", [])
    scored: list[dict[str, Any]] = []

    for rec in records:
        dates = rec.get("날짜", [])
        day_results: dict[str, Any] = {}
        for ds in dates:
            if ds >= today_str:
                continue
            old = prev_days.get(rec.get("공연"), {}).get(ds)
            if old and old.get("판정") in ("차량형", "지하철형"):
                day_results[ds] = old  # 한 번 낸 판정은 고정한다
                continue
            info = daily.get(ds)
            if not info or not info.get("새벽실측있음") or info.get("바로잡은최대") is None:
                day_results[ds] = {"판정": "보류", "보류이유": "새벽 바탕값 부족"}
                continue
            if info.get("수집건수", 0) < MIN_DAY_POINTS:
                day_results[ds] = {"판정": "보류", "보류이유": f"하루 수집 {info.get('수집건수', 0)}건(기준 {MIN_DAY_POINTS}건)"}
                continue
            baseline, base_note = month_weekday_baseline(ds, daily, concert_dates, week_meta)
            if baseline is None or baseline <= 0:
                day_results[ds] = {"판정": "보류", "보류이유": base_note}
                continue
            adj_max = int(info["바로잡은최대"])
            excess_ratio = (adj_max - baseline) / baseline if baseline > 0 else 0.0
            actual = "차량형" if excess_ratio >= 0.5 else "지하철형"
            day_results[ds] = {
                "바로잡은최대": adj_max,
                "기준값": baseline,
                "기준근거": base_note,
                "초과율퍼센트": round(excess_ratio * 100, 1),
                "판정": actual,
            }

        forecast = rec.get("예보", "")
        next_day_forecast = None
        # 첫날 실측이 판정되면 둘째 날부터는 그 결과로 예보를 갱신한다(원 예보는 그대로 보관)
        if len(dates) > 1 and day_results.get(dates[0], {}).get("판정") in ("차량형", "지하철형"):
            next_day_forecast = day_results[dates[0]]["판정"]

        # 예보 채점과 별도로, 그날 공원 전체 관측값과 겹친 공연을 기록한다(한 공연 몫으로 돌리지 않음)
        park_obs: dict[str, Any] = {}
        for ds in day_results:
            info = daily.get(ds) or {}
            overlaps = overlapping_shows(ds, rec.get("장소", ""), data)
            day_results[ds].setdefault("겹침공연", overlaps)
            if info:
                park_obs[ds] = {
                    "새벽최솟값": info.get("새벽최솟값"),
                    "최대원본값": info.get("최대원본값"),
                    "최대시각": info.get("최대시각"),
                    "새벽기준뺀최대": info.get("바로잡은최대"),
                    "수집건수": info.get("수집건수"),
                    "겹침공연": overlaps,
                }
        overlap_days = sum(1 for r in day_results.values() if r.get("겹침공연"))

        judged = {d: r for d, r in day_results.items() if r.get("판정") in ("차량형", "지하철형")}
        held_cnt = len(day_results) - len(judged)
        done_cnt = len(judged)
        total_cnt = len(dates)

        if not day_results:
            result_text = "공연 뒤 채점"
            hit_text = "-"
        elif done_cnt == 0:
            result_text = f"채점 보류 ({held_cnt}일)"
            hit_text = "보류"
        else:
            day_results_all = day_results
            day_results = judged
            car_days = sum(1 for r in day_results.values() if r["판정"] == "차량형")
            sub_days = done_cnt - car_days
            overall = "차량형" if car_days >= sub_days else "지하철형"
            max_pct = max(r["초과율퍼센트"] for r in day_results.values())
            sign = "+" if max_pct >= 0 else ""

            if held_cnt:
                result_text = f"{overall} ({done_cnt}일 판정 · {held_cnt}일 보류)"
                hit_text = "-"
            elif done_cnt < total_cnt:
                result_text = f"진행 중 ({done_cnt}/{total_cnt}일 · {overall})"
                hit_text = "-"
            else:
                result_text = f"{overall} ({sign}{round(max_pct)}%)"
                if forecast in ("차량형", "지하철형"):
                    hit_text = "맞힘" if overall == forecast else "빗나감"
                elif next_day_forecast and total_cnt > 1:
                    follow_days = [day_results[d]["판정"] for d in dates[1:] if d in day_results]
                    hits = sum(1 for p in follow_days if p == next_day_forecast)
                    hit_text = "맞힘" if follow_days and hits >= len(follow_days) / 2 else "빗나감"
                else:
                    hit_text = "첫날 기록"
            day_results = day_results_all

        entry = {
            "공연": rec.get("공연"),
            "장소": rec.get("장소"),
            "날짜": dates,
            "예보": forecast,
            "확신": rec.get("확신", "-"),
            "근거": rec.get("근거", ""),
            "일별결과": day_results,
            "결과": result_text,
            "맞힘여부": hit_text,
        }
        if next_day_forecast:
            entry["다음날예보"] = next_day_forecast
        if overlap_days:
            entry["결과"] = f"{result_text} · 다른 공연과 겹친 날 {overlap_days}일(공원 전체 관측)"
        if park_obs:
            entry["공원전체관측"] = park_obs
        scored.append(entry)

    return scored


def run(seed_only: bool = False) -> int:
    data = load_json(DATA_PATH)
    now_dt = now_kst()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    today_str = now_dt.strftime("%Y-%m-%d")

    if LIVE_PATH.exists():
        live = load_json(LIVE_PATH)
    else:
        live = {
            "갱신시각": data.get("생성시각", now_str),
            "실시간수집": list(data.get("실시간수집", [])),
            "바탕값_추정": data.get("바탕값_추정", 1104),
            "일별집계": {},
            "주간예측": {"조회시각": None, "days": []},
            "일별기관예측": {},
            "예보채점": [],
            "실패기록": [],
        }

    series: list[dict[str, Any]] = list(live.get("실시간수집", []))
    failures: list[dict[str, Any]] = list(live.get("실패기록", []))
    week_meta: dict[str, Any] = dict(live.get("일별기관예측", {}))
    week_latest: dict[str, Any] = dict(live.get("주간예측", {"조회시각": None, "days": []}))

    if not seed_only:
        # 1) 실시간 주차현황 호출
        try:
            p_payload = fetch_json(PARKING_URL)
            p_val = parse_parking_sum(p_payload)
            if not series or series[-1].get("t", "")[:16] != now_str[:16]:
                series.append({"t": now_str, "v": p_val})
        except (HTTPError, URLError, TimeoutError, ValueError, OSError) as exc:
            failures.append({"t": now_str, "대상": "실시간주차", "오류": str(exc)})

        # 2) 주간 예측 호출
        try:
            w_payload = fetch_json(WEEK_URL)
            days = w_payload.get("days", []) if isinstance(w_payload, dict) else []
            if isinstance(days, list) and days:
                week_latest = {"조회시각": now_str, "days": days}
                for item in days:
                    ds = item.get("date")
                    if ds:
                        week_meta[ds] = {
                            "dow": item.get("dow"),
                            "isHoliday": bool(item.get("isHoliday", False)),
                            "perfCount": int(item.get("perfCount", 0) or 0),
                            "idolCount": int(item.get("idolCount", 0) or 0),
                            "peakHour": item.get("peakHour"),
                            "peakPercent": item.get("peakPercent"),
                            "congestionLevel": item.get("congestionLevel"),
                        }
        except (HTTPError, URLError, TimeoutError, ValueError, OSError) as exc:
            failures.append({"t": now_str, "대상": "주간예측", "오류": str(exc)})

    # 최근 60일 이내 시계열만 상세 보존 (일별집계는 영구 보존)
    cutoff_str = (now_dt - timedelta(days=MAX_SERIES_DAYS)).strftime("%Y-%m-%d")
    series.sort(key=lambda r: r.get("t", ""))
    daily = merge_daily_summary(live.get("일별집계", {}), series)
    series = [r for r in series if str(r.get("t", ""))[:10] >= cutoff_str]

    # 가장 최근 새벽 최솟값 추정
    latest_dawn = int(data.get("바탕값_추정", 1104))
    for ds in reversed(sorted(daily.keys())):
        if daily[ds].get("새벽최솟값") is not None:
            latest_dawn = int(daily[ds]["새벽최솟값"])
            break

    scored = score_forecasts(data, daily, week_meta, today_str, live.get("예보채점", []))

    updated = {
        "갱신시각": data.get("생성시각", now_str) if seed_only else now_str,
        "실시간수집": series,
        "바탕값_추정": latest_dawn,
        "일별집계": daily,
        "주간예측": week_latest,
        "일별기관예측": week_meta,
        "예보채점": scored,
        "실패기록": failures[-MAX_FAILURE_LOGS:],
    }
    save_json_atomic(LIVE_PATH, updated)
    print(
        f"[collect] ok | points={len(series)} days={len(daily)} "
        f"dawn_min={latest_dawn} failures={len(failures)}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="올팍 이동예보 실시간 수집 및 채점")
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="외부 호출 없이 site/data.json 기준으로 site/live.json 초기화",
    )
    args = parser.parse_args()
    return run(seed_only=args.seed_only)


if __name__ == "__main__":
    sys.exit(main())
