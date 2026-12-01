"""
가격 이력 무결성 점검 — 주식 분할/병합이 반영되지 않은 구간을 찾아 이력을 다시 받는다.

왜 필요한가
  처음 10년치를 받아 둔 뒤에는 새 날짜만 덧붙인다(incremental.py). 그 사이에 분할이 생기면
  데이터 소스(yfinance · pykrx)는 과거 가격을 분할 기준으로 다시 조정하지만, DB 에 이미 저장된
  과거 행은 그대로 남는다. 그 결과 분할일에 가격이 1/3 로 "폭락"한 것처럼 보이고 기간 수익률,
  52주 고저, 이동평균이 모두 틀어진다. (예: SOXX 2026-11-05 1→3 분할 → 1개월 -70%)

어떻게 찾나 (네트워크 없이 DB 만으로)
  각 행에는 소스가 준 등락률(change_pct)이 함께 저장된다. 이 값은 소스의 조정된 가격 기준이라
  분할일에도 평범한 값(예: -1%)이다. 반면 DB 의 전일 종가 → 당일 종가 변화는 분할 배수만큼
  어긋난다(-66%). 두 값이 SPLIT_TOL_PCT 이상 차이 나는 날을 "끊긴 날"로 본다.
  change_pct 가 비어 있는 오래된 행은 하루 +80% 초과 / -45% 미만 변화만 후보로 본다.

보조 점검 (미국 종목)
  분할 당일 소스가 아직 과거 가격을 조정하지 않은 채 받으면 저장된 등락률도 같이 튀어 위 방법으로는
  안 보인다. 그래서 Yahoo 의 분할 이벤트(최근 SPLIT_LOOKBACK_DAYS 일)를 일괄 조회해 분할 직전
  거래일 종가를 DB 와 비교한다 (find_unadjusted_splits_us).

어떻게 고치나
  끊긴 날이 있는 종목은 저장된 가장 이른 날짜부터 오늘까지를 소스에서 다시 받아
  한 트랜잭션으로 통째로 교체한다. 잘못 잡혀도 같은 값으로 덮어쓸 뿐이라 안전하다.

실행
  python price_integrity.py --dry-run          # 점검만
  python price_integrity.py                    # 점검 + 복구 (최대 --max 종목)
  python price_integrity.py --tickers SOXX ITA # 지정 종목 강제 재수집
incremental.py 도 매 실행 끝에 repair_breaks() 를 호출해 새 분할을 자동으로 고친다.
"""
from __future__ import annotations

import argparse
import math
import time
from datetime import datetime

from db import get_conn

SPLIT_TOL_PCT = 5.0       # 실제 변화와 저장된 등락률의 허용 차이 (%p)
NULL_JUMP_UP_PCT = 80.0   # change_pct 가 없을 때 끊김으로 볼 하루 상승폭
NULL_JUMP_DOWN_PCT = -45.0
DEFAULT_MAX_TICKERS = 20  # 한 번에 재수집할 최대 종목 수 (레이트 리밋 보호)
MIN_COVERAGE = 0.8        # 재수집 결과가 기존 행 수의 이 비율 미만이면 교체하지 않음


def find_breaks(ticker: str | None = None, since: str | None = None) -> list[dict]:
    """
    끊긴 날 목록. since 를 주면 그 날짜 이후(포함) 행만 보되, 전일 종가는 그 이전 행도 쓴다.
    반환: [{ticker, date, prev_date, prev_close, close, change_pct, actual_pct}]
    """
    where_t = "WHERE ticker = ?" if ticker else ""
    outer = ["AND date >= ?"] if since else []
    # actual_pct 를 서브쿼리에서 한 번 계산해 두고 바깥에서 비교 (양쪽 DB 공용 SQL)
    sql = f"""
        SELECT ticker, date, prev_date, prev_close, close, change_pct, actual_pct FROM (
            SELECT ticker, date, prev_date, prev_close, close, change_pct,
                   (close / prev_close - 1) * 100.0 AS actual_pct
            FROM (
                SELECT ticker, date, close, change_pct,
                       LAG(date)  OVER (PARTITION BY ticker ORDER BY date) AS prev_date,
                       LAG(close) OVER (PARTITION BY ticker ORDER BY date) AS prev_close
                FROM daily_prices {where_t}
            ) w
            WHERE prev_close IS NOT NULL AND prev_close > 0 AND close > 0
        ) x
        WHERE (
            (change_pct BETWEEN -1000 AND 1000
                AND ABS(actual_pct - change_pct) > ?)
            OR (NOT COALESCE(change_pct BETWEEN -1000 AND 1000, FALSE)
                AND (actual_pct > ? OR actual_pct < ?))
        ) {' '.join(outer)}
        ORDER BY ticker, date
    """
    # 유효한 등락률 = BETWEEN -1000 AND 1000. NULL 은 거짓이 되고, Postgres 의 NaN 도
    # (NaN 은 모든 수보다 크게 취급되므로) 거짓이 되어 "등락률 없음" 쪽으로 분류된다.
    # SQLite 는 NaN 을 NULL 로 저장한다.
    bind = [*([ticker] if ticker else []), SPLIT_TOL_PCT, NULL_JUMP_UP_PCT, NULL_JUMP_DOWN_PCT]
    if since:
        bind.append(since)
    conn = get_conn()
    try:
        rows = conn.execute(sql, bind).fetchall()
    finally:
        conn.close()
    cols = ["ticker", "date", "prev_date", "prev_close", "close", "change_pct", "actual_pct"]
    return [dict(zip(cols, r)) for r in rows]


SPLIT_LOOKBACK_DAYS = 400     # 이 기간 안의 소스 분할 이벤트를 확인 (52주 지표 범위 + 여유)
SPLIT_PRICE_TOL = 0.02         # 분할 직전 종가가 소스와 이 비율 넘게 다르면 미반영으로 본다
US_BATCH = 80                  # yfinance 일괄 조회 묶음 크기


def find_unadjusted_splits_us(tickers: list[str], lookback_days: int = SPLIT_LOOKBACK_DAYS) -> list[dict]:
    """
    Yahoo 의 분할/병합 이벤트로 미반영 여부를 확인한다 (미국 종목).

    등락률 비교(find_breaks)는 분할 당일 소스가 아직 과거 가격을 조정하지 않은 채 받은 경우,
    저장된 등락률도 분할 배수만큼 튀어 둘이 일치해 버려 놓친다 (실제로 ITA·BITO 가 그랬다).
    그래서 소스가 알려 주는 분할일 직전 거래일의 종가를 DB 값과 직접 비교한다.
    소스의 Close 는 이미 분할 조정된 값이므로, DB 가 분할 전 가격이면 배수만큼 차이 난다.
    """
    import yfinance as yf
    from datetime import timedelta

    if not tickers:
        return []
    start = (datetime.today() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    found: list[dict] = []
    for i in range(0, len(tickers), US_BATCH):
        chunk = tickers[i:i + US_BATCH]
        try:
            df = yf.download(chunk, start=start, auto_adjust=False, actions=True,
                             progress=False, threads=True, group_by="column")
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] 분할 이벤트 조회 실패 ({chunk[0]}…): {e}")
            continue
        if df is None or df.empty or "Stock Splits" not in df.columns.get_level_values(0):
            continue
        splits, closes = df["Stock Splits"], df["Close"]
        if not hasattr(splits, "columns"):  # 종목 1개면 Series
            splits, closes = splits.to_frame(chunk[0]), closes.to_frame(chunk[0])
        for t in splits.columns:
            ev = splits[t].dropna()
            ev = ev[ev != 0]
            if ev.empty:
                continue
            src = closes[t].dropna()
            src.index = src.index.strftime("%Y-%m-%d")
            for d, factor in ev.items():
                sd = d.strftime("%Y-%m-%d")
                before = src[src.index < sd]
                if before.empty:
                    continue
                ref_date, ref_close = before.index[-1], float(before.iloc[-1])
                conn = get_conn()
                try:
                    row = conn.execute(
                        "SELECT close FROM daily_prices WHERE ticker = ? AND date = ?", (t, ref_date)
                    ).fetchone()
                finally:
                    conn.close()
                if not row or row[0] is None or ref_close <= 0:
                    continue
                ratio = float(row[0]) / ref_close
                if abs(ratio - 1) > SPLIT_PRICE_TOL:
                    found.append({"ticker": t, "split_date": sd, "factor": float(factor),
                                  "ref_date": ref_date, "db_close": float(row[0]),
                                  "src_close": ref_close, "ratio": ratio})
    return found


def _clean(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def refetch_history(ticker: str, market: str) -> dict:
    """저장된 가장 이른 날짜 ~ 오늘을 소스에서 다시 받아 통째로 교체."""
    from incremental import fetch_for_market  # 순환 import 방지

    conn = get_conn()
    try:
        first, n_old = conn.execute(
            "SELECT MIN(date), COUNT(*) FROM daily_prices WHERE ticker = ?", (ticker,)
        ).fetchone()
    finally:
        conn.close()
    if not first:
        return {"ticker": ticker, "status": "skip", "reason": "저장된 가격 없음"}

    today = datetime.today().strftime("%Y-%m-%d")
    df = fetch_for_market(ticker, market, first, today)
    if df is None or df.empty:
        return {"ticker": ticker, "status": "error", "reason": "소스에서 빈 결과"}
    if len(df) < n_old * MIN_COVERAGE:
        return {
            "ticker": ticker, "status": "error",
            "reason": f"재수집 행 수 부족 ({len(df)} < 기존 {n_old} × {MIN_COVERAGE})",
        }

    rows = []
    for d, r in df.iterrows():
        o, h, l, c = (_clean(r.open), _clean(r.high), _clean(r.low), _clean(r.close))
        if None in (o, h, l, c):
            continue
        vol = _clean(r.volume)
        rows.append((ticker, d, o, h, l, c, int(vol) if vol is not None else 0, _clean(r.change_pct)))

    conn = get_conn()
    try:
        with conn:  # 한 트랜잭션: 실패하면 기존 이력 그대로
            conn.execute("DELETE FROM daily_prices WHERE ticker = ?", (ticker,))
            conn.executemany(
                """INSERT INTO daily_prices
                   (ticker, date, open, high, low, close, volume, change_pct)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
    finally:
        conn.close()
    remaining = find_breaks(ticker)
    return {
        "ticker": ticker, "status": "ok", "old_rows": n_old, "new_rows": len(rows),
        "from": first, "to": today, "remaining_breaks": len(remaining),
    }


def _is_kr(ticker: str, market: str) -> bool:
    import re
    return market in {"KOSPI", "KOSDAQ", "ETF"} or bool(re.match(r"^\d{6}$", ticker))


def _markets() -> dict[str, str]:
    conn = get_conn()
    try:
        return {t: m for t, m in conn.execute("SELECT ticker, market FROM tickers").fetchall()}
    finally:
        conn.close()


def repair_breaks(
    tickers: list[str] | None = None,
    max_tickers: int = DEFAULT_MAX_TICKERS,
    dry_run: bool = False,
    sleep_sec: float = 0.5,
) -> list[dict]:
    """
    tickers 를 주면 점검 없이 그 종목들을 재수집, 아니면 전체 점검 후 끊긴 종목만 재수집.
    반환: 종목별 결과 목록.
    """
    from backfill import log_ingestion

    markets = _markets()
    if tickers:
        targets = [t for t in tickers if t in markets]
        missing = sorted(set(tickers) - set(targets))
        if missing:
            print(f"[WARN] tickers 테이블에 없는 종목은 건너뜀: {', '.join(missing)}")
    else:
        breaks = find_breaks()
        by_t: dict[str, list[dict]] = {}
        for b in breaks:
            by_t.setdefault(b["ticker"], []).append(b)
        print(f"[INFO] 가격 이력 점검: 끊긴 종목 {len(by_t)}개")
        for t, bs in by_t.items():
            for b in bs[:3]:
                cp = "없음" if b["change_pct"] is None else f"{b['change_pct']:+.2f}%"
                print(f"  {t:<8} {b['prev_date']} → {b['date']}  {b['prev_close']:.2f} → {b['close']:.2f}"
                      f"  (실제 {b['actual_pct']:+.1f}%, 소스 등락률 {cp})")
            if len(bs) > 3:
                print(f"  {t:<8} … 외 {len(bs) - 3}건")
        targets = list(by_t)

        # 소스 분할 이벤트 대조 (미국 종목). 등락률 비교가 놓친 미반영 분할을 잡는다.
        us = sorted(t for t, m in markets.items() if not _is_kr(t, m))
        try:
            unadj = find_unadjusted_splits_us(us)
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] 분할 이벤트 대조 실패 — {e}")
            unadj = []
        extra = [u for u in unadj if u["ticker"] not in by_t]
        print(f"[INFO] 소스 분할 이벤트 대조: 미반영 {len(unadj)}건 (등락률 점검에서 놓친 것 {len(extra)}건)")
        for u in unadj:
            print(f"  {u['ticker']:<8} 분할 {u['split_date']} (×{u['factor']:g}) 직전 {u['ref_date']}"
                  f" DB {u['db_close']:.2f} vs 소스 {u['src_close']:.2f} (×{u['ratio']:.3f})")
        for u in extra:
            if u["ticker"] not in targets:
                targets.append(u["ticker"])

    if len(targets) > max_tickers:
        print(f"[WARN] 대상 {len(targets)}개 중 {max_tickers}개만 이번에 처리 (나머지는 다음 실행)")
        targets = targets[:max_tickers]
    if dry_run or not targets:
        return [{"ticker": t, "status": "dry-run" if dry_run else "skip"} for t in targets]

    results = []
    for t in targets:
        try:
            res = refetch_history(t, markets.get(t, ""))
        except Exception as e:  # noqa: BLE001
            res = {"ticker": t, "status": "error", "reason": str(e)}
        results.append(res)
        if res["status"] == "ok":
            print(f"  [재수집] {t}: {res['old_rows']} → {res['new_rows']}행 ({res['from']} ~ {res['to']}),"
                  f" 남은 끊김 {res['remaining_breaks']}건")
            log_ingestion(t, res["from"], res["to"], res["new_rows"], "ok", "repair: history refetched")
        else:
            print(f"  [재수집 실패] {t}: {res.get('reason')}")
            log_ingestion(t, "", "", 0, "error", f"repair: {res.get('reason')}")
        time.sleep(sleep_sec)
    return results


def main() -> None:
    p = argparse.ArgumentParser(description="분할/병합 미반영 가격 이력 점검·복구")
    p.add_argument("--dry-run", action="store_true", help="점검 결과만 출력")
    p.add_argument("--tickers", nargs="*", help="점검 없이 이 종목들을 강제 재수집")
    p.add_argument("--max", type=int, default=DEFAULT_MAX_TICKERS, help="한 번에 재수집할 최대 종목 수")
    p.add_argument("--no-revalidate", action="store_true", help="복구 후 웹 캐시 무효화 생략")
    args = p.parse_args()

    results = repair_breaks(args.tickers or None, max_tickers=args.max, dry_run=args.dry_run)
    fixed = [r for r in results if r["status"] == "ok"]
    failed = [r for r in results if r["status"] == "error"]
    print(f"[OK] 재수집 {len(fixed)}종목, 실패 {len(failed)}종목")

    if fixed and not args.no_revalidate:
        try:
            from process_pending import trigger_revalidate
            trigger_revalidate()
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] revalidate 실패 — {e}")


if __name__ == "__main__":
    main()
