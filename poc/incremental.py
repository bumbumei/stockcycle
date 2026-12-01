"""
일 단위 증분 수집 스크립트. 장 마감 후 cron/GitHub Actions로 실행.

각 종목의 market 컬럼을 기준으로 소스를 라우팅:
  - KOSPI / KOSDAQ          → pykrx (backfill.fetch_ohlcv)
  - NASDAQ / NYSE / US_OTHER → yfinance (backfill_us.fetch_ohlcv_us)

최근 OVERLAP_DAYS 일은 매번 다시 받아 덮어쓴다 (장중에 저장된 가격을 확정 종가로 교체).
끝에 price_integrity.repair_breaks() 로 분할/병합 미반영 구간을 찾아 해당 종목 이력을 다시 받는다.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta

from tqdm import tqdm

from db import get_conn
from backfill import fetch_ohlcv as fetch_ohlcv_kr, save_ohlcv, log_ingestion
from backfill_us import fetch_ohlcv_us
from backfill_macro import incremental_macro, INDICATORS


# 마지막 저장일보다 이만큼 앞에서부터 다시 받아 덮어쓴다.
# GitHub 예약 실행은 몇 시간씩 늦게 시작해 장중에 돌기도 한다 (예: 미국장 중인 19:06 UTC).
# 그때 받은 "오늘" 행은 장중 가격인데, 다음 실행이 마지막 날짜 다음 날부터만 받으면 그 값이
# 종가로 영구히 남는다. 최근 며칠을 매번 다시 받으면 다음 실행에서 확정 종가로 바뀐다.
OVERLAP_DAYS = 7

KR_MARKETS = {"KOSPI", "KOSDAQ", "ETF"}
US_MARKETS = {"NASDAQ", "NYSE", "US_OTHER", "PCX"}


def get_last_date(ticker: str) -> str | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT MAX(date) FROM daily_prices WHERE ticker = ?", (ticker,)
        ).fetchone()
        return row[0] if row and row[0] else None
    finally:
        conn.close()


def get_last_dates(conn) -> dict[str, str]:
    """종목별 마지막 저장 날짜를 한 번의 쿼리로."""
    rows = conn.execute(
        "SELECT ticker, MAX(date) FROM daily_prices GROUP BY ticker"
    ).fetchall()
    return {t: d for t, d in rows if d}


def get_all_tickers_with_market() -> list[tuple[str, str]]:
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT ticker, market FROM tickers"
        ).fetchall()
    finally:
        conn.close()


def fetch_for_market(ticker: str, market: str, start_iso: str, end_iso: str):
    """
    market에 따라 적절한 소스 호출. start/end는 'YYYY-MM-DD'.

    KR_MARKETS → pykrx
    그 외(미국 거래소, 알 수 없는 시장) → yfinance
    티커가 6자리 숫자인지도 함께 검사해서 이중 안전망.
    """
    import re
    is_kr_code = bool(re.match(r"^\d{6}$", ticker))

    if market in KR_MARKETS or is_kr_code:
        start = start_iso.replace("-", "")
        end = end_iso.replace("-", "")
        return fetch_ohlcv_kr(ticker, start, end)
    # 미국 / 기타 — yfinance 로 시도
    end_dt = datetime.strptime(end_iso, "%Y-%m-%d") + timedelta(days=1)
    return fetch_ohlcv_us(ticker, start_iso, end_dt.strftime("%Y-%m-%d"))


def incremental_update(sleep_sec: float = 0.3) -> None:
    tickers = get_all_tickers_with_market()
    today_iso = datetime.today().strftime("%Y-%m-%d")
    print(f"[INFO] 증분 업데이트: {len(tickers)}개 종목 → {today_iso} 까지")

    # 연결 하나를 끝까지 재사용한다. 러너(미국) → Neon(싱가포르) 연결 수립이 1초 안팎이라
    # 종목마다 새로 맺으면(조회·저장·로그 3번) 354종목에 25분 넘게 걸려 30분 제한에 걸렸다.
    conn = get_conn()
    last_dates = get_last_dates(conn)
    for t, market in tqdm(tickers, desc="Incremental"):
        last = last_dates.get(t)
        if last:
            start_dt = datetime.strptime(last, "%Y-%m-%d") - timedelta(days=OVERLAP_DAYS)
            start_iso = start_dt.strftime("%Y-%m-%d")
        else:
            start_iso = today_iso  # 기록 없으면 오늘만

        try:
            df = fetch_for_market(t, market, start_iso, today_iso)
            n = save_ohlcv(t, df, conn=conn)
            log_ingestion(t, start_iso, today_iso, n, "ok", conn=conn)
            tqdm.write(f"  {t} [{market}]: +{n} rows ({start_iso} ~ {today_iso})")
        except Exception as e:  # noqa: BLE001
            # 연결 자체가 끊긴 경우를 대비해 새 연결로 기록하고 이후에도 그 연결을 쓴다
            try:
                log_ingestion(t, start_iso, today_iso, 0, "error", str(e), conn=conn)
            except Exception:  # noqa: BLE001
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = get_conn()
                log_ingestion(t, start_iso, today_iso, 0, "error", str(e), conn=conn)
            tqdm.write(f"  {t} [{market}]: ERROR — {e}")
        time.sleep(sleep_sec)
    conn.close()

    print("[OK] 증분 업데이트 완료")

    # 분할/병합이 생긴 종목은 과거 이력이 분할 전 가격으로 남아 수익률이 틀어진다 → 점검·재수집
    try:
        from price_integrity import repair_breaks
        repair_breaks(sleep_sec=sleep_sec)
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] 가격 이력 점검 실패 — {e}")


def main() -> None:
    p = argparse.ArgumentParser(description="일별 증분 수집 (한/미 + 매크로)")
    p.add_argument("--sleep", type=float, default=0.3)
    p.add_argument("--skip-macro", action="store_true",
                   help="매크로 지표 업데이트 생략")
    p.add_argument("--only-macro", action="store_true",
                   help="매크로 지표만 업데이트 (종목 skip)")
    args = p.parse_args()

    if not args.only_macro:
        incremental_update(sleep_sec=args.sleep)

    if not args.skip_macro:
        print("\n[INFO] 매크로 지표 증분 업데이트")
        incremental_macro(list(INDICATORS.keys()), sleep_sec=args.sleep)

    # Vercel ISR 무효화 (REVALIDATE_URL/SECRET 설정 시)
    try:
        from process_pending import trigger_revalidate
        trigger_revalidate()
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] revalidate trigger 임포트 실패 — {e}")


if __name__ == "__main__":
    main()
