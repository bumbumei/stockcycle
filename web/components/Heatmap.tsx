"use client";

import { useMemo, useState } from "react";
import { MonthlyReturn, MonthlyStat } from "@/lib/db";
import type { WeekInMonth } from "@/lib/stock";

const MONTHS = ["1월","2월","3월","4월","5월","6월","7월","8월","9월","10월","11월","12월"];

/** 수익률 → 배경색 (음:빨강, 양:초록, 0:회색). */
function returnColor(r: number | null | undefined): string {
  if (r === null || r === undefined || Number.isNaN(r)) return "#1f2937";
  const clamp = Math.max(-15, Math.min(15, r)) / 15; // -1 ~ 1
  if (clamp >= 0) {
    const a = 0.15 + clamp * 0.7;
    return `rgba(34,197,94,${a.toFixed(3)})`; // green-500
  }
  const a = 0.15 + -clamp * 0.7;
  return `rgba(239,68,68,${a.toFixed(3)})`; // red-500
}

/** 상승확률 → 색 (50% 기준, 50% 이상이면 초록 계열). */
function probColor(p: number): string {
  const delta = (p - 50) / 50; // -1 ~ 1
  if (delta >= 0) {
    const a = 0.2 + delta * 0.75;
    return `rgba(34,197,94,${a.toFixed(3)})`;
  }
  const a = 0.2 + -delta * 0.75;
  return `rgba(239,68,68,${a.toFixed(3)})`;
}

type Props = {
  returns: MonthlyReturn[];
  stats: MonthlyStat[];
  /** (연, 월, 주차)별 수익률. 주면 월을 클릭해 그 달의 주차별 수익률을 펼쳐 볼 수 있다. */
  weeks?: WeekInMonth[];
};

export default function Heatmap({ returns, stats, weeks }: Props) {
  const [selected, setSelected] = useState<number | null>(null);
  const canDrill = Boolean(weeks && weeks.length > 0);
  const pick = (m: number) => {
    if (canDrill) setSelected((cur) => (cur === m ? null : m));
  };

  if (returns.length === 0) {
    return (
      <p className="text-gray-400">데이터가 없습니다. 먼저 backfill로 수집하세요.</p>
    );
  }

  // 연도별 그리드로 재구성
  const byYear = new Map<number, Record<number, number>>();
  for (const r of returns) {
    const row = byYear.get(r.year) ?? {};
    row[r.month] = r.return_pct;
    byYear.set(r.year, row);
  }
  const years = Array.from(byYear.keys()).sort((a, b) => b - a);

  return (
    <div className="space-y-6">
      {/* 연도 × 월 히트맵 */}
      <div>
        <h3 className="text-sm font-semibold text-gray-300 mb-2">
          연-월별 수익률 (%)
          {canDrill && (
            <span className="ml-2 text-[11px] font-normal text-gray-500">
              월을 누르면 그 달의 주차별 수익률이 아래에 펼쳐집니다
            </span>
          )}
        </h3>
        <div className="overflow-x-auto">
          <table className="text-xs font-mono border-separate border-spacing-0.5">
            <thead>
              <tr>
                <th className="text-right px-2 text-gray-400 whitespace-nowrap">연도</th>
                {MONTHS.map((m, i) => (
                  <th key={m} className="w-14 text-center text-gray-400 font-normal p-0">
                    {canDrill ? (
                      <button
                        type="button"
                        onClick={() => pick(i + 1)}
                        aria-pressed={selected === i + 1}
                        className={`w-full rounded py-0.5 transition ${
                          selected === i + 1
                            ? "bg-amber-500 text-gray-900 font-semibold"
                            : "hover:bg-gray-800 hover:text-white underline decoration-dotted underline-offset-2"
                        }`}
                      >
                        {m}
                      </button>
                    ) : (
                      m
                    )}
                  </th>
                ))}
                <th className="w-16 text-center text-gray-400 pl-3">연간</th>
              </tr>
            </thead>
            <tbody>
              {years.map((y) => {
                const row = byYear.get(y)!;
                const annual = Object.values(row).reduce((a, b) => a + b, 0);
                return (
                  <tr key={y}>
                    <td className="text-right pr-2 text-gray-300">{y}</td>
                    {MONTHS.map((_, i) => {
                      const m = i + 1;
                      const v = row[m];
                      return (
                        <td
                          key={m}
                          onClick={() => pick(m)}
                          className={`w-14 h-8 text-center ${canDrill ? "cursor-pointer" : ""}`}
                          style={{
                            backgroundColor: returnColor(v),
                            color: "white",
                            outline: selected === m ? "1px solid #f59e0b" : undefined,
                          }}
                          title={v !== undefined ? `${y}년 ${m}월: ${v.toFixed(2)}%` : "데이터 없음"}
                        >
                          {v !== undefined ? v.toFixed(1) : "-"}
                        </td>
                      );
                    })}
                    <td
                      className="w-16 text-center pl-3 text-gray-200 font-semibold"
                      style={{ color: annual >= 0 ? "#4ade80" : "#f87171" }}
                    >
                      {annual.toFixed(1)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {canDrill && selected !== null && (
        <WeeklyPanel month={selected} weeks={weeks!} onClose={() => setSelected(null)} />
      )}

      {/* 월별 집계 (상승확률) */}
      <div>
        <h3 className="text-sm font-semibold text-gray-300 mb-2">
          월별 상승 확률 (10년 평균)
        </h3>
        <div className="grid grid-cols-12 gap-1">
          {stats.map((s) => (
            <div
              key={s.month}
              onClick={() => pick(s.month)}
              className={`text-center rounded py-3 ${canDrill ? "cursor-pointer" : ""}`}
              style={{
                backgroundColor: probColor(s.up_probability),
                outline: selected === s.month ? "2px solid #f59e0b" : undefined,
              }}
              title={`${s.month}월: 상승확률 ${s.up_probability.toFixed(1)}%, 평균수익 ${s.avg_return.toFixed(2)}%`}
            >
              <div className="text-xs text-gray-100">{s.month}월</div>
              <div className="text-lg font-bold text-white">
                {s.up_probability.toFixed(0)}%
              </div>
              <div className="text-[10px] text-gray-100">
                {s.avg_return >= 0 ? "+" : ""}{s.avg_return.toFixed(1)}%
              </div>
            </div>
          ))}
        </div>
        <p className="text-xs text-gray-500 mt-2">
          ※ 과거 패턴은 미래 수익을 보장하지 않으며, 본 정보는 투자 권유가 아닙니다.
        </p>
      </div>
    </div>
  );
}

/** 선택한 달의 연도 × 주차 수익률. */
function WeeklyPanel({
  month,
  weeks,
  onClose,
}: {
  month: number;
  weeks: WeekInMonth[];
  onClose: () => void;
}) {
  const { years, byYear, maxWeek, summary } = useMemo(() => {
    const rows = weeks.filter((w) => w.month === month);
    const byYear = new Map<number, Map<number, WeekInMonth>>();
    let maxWeek = 0;
    for (const w of rows) {
      const m = byYear.get(w.year) ?? new Map<number, WeekInMonth>();
      m.set(w.week, w);
      byYear.set(w.year, m);
      if (w.week > maxWeek) maxWeek = w.week;
    }
    const years = Array.from(byYear.keys()).sort((a, b) => b - a);
    const summary = Array.from({ length: maxWeek }, (_, i) => {
      const xs = rows.filter((w) => w.week === i + 1).map((w) => w.return_pct);
      return {
        n: xs.length,
        avg: xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null,
        up: xs.length ? (xs.filter((x) => x > 0).length / xs.length) * 100 : null,
      };
    });
    return { years, byYear, maxWeek, summary };
  }, [weeks, month]);

  const weekNos = Array.from({ length: maxWeek }, (_, i) => i + 1);
  const md = (iso: string) => `${Number(iso.slice(5, 7))}/${Number(iso.slice(8, 10))}`;

  return (
    <div className="bg-gray-900 border border-amber-700/40 rounded p-3" data-weekly-month={month}>
      <div className="flex items-center justify-between gap-3 mb-2">
        <h3 className="text-sm font-semibold text-gray-200">
          {month}월 주차별 수익률 (%) <span className="text-[11px] font-normal text-gray-500">{years.length}개 연도</span>
        </h3>
        <button
          type="button"
          onClick={onClose}
          className="text-xs px-2 py-0.5 rounded border border-gray-700 text-gray-400 hover:text-white"
        >
          닫기
        </button>
      </div>
      {years.length === 0 ? (
        <p className="text-xs text-gray-500">이 달의 데이터가 없습니다.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="text-xs font-mono border-separate border-spacing-0.5">
            <thead>
              <tr>
                <th className="text-right px-2 text-gray-400 font-normal">연도</th>
                {weekNos.map((n) => (
                  <th key={n} className="w-20 text-center text-gray-400 font-normal">{n}주차</th>
                ))}
                <th className="w-16 text-center text-gray-400 font-normal pl-3">월 합계</th>
              </tr>
            </thead>
            <tbody>
              {years.map((y) => {
                const row = byYear.get(y)!;
                const total =
                  (Array.from(row.values()).reduce((acc, w) => acc * (1 + w.return_pct / 100), 1) - 1) * 100;
                return (
                  <tr key={y}>
                    <td className="text-right pr-2 text-gray-300">{y}</td>
                    {weekNos.map((n) => {
                      const w = row.get(n);
                      return (
                        <td
                          key={n}
                          className="w-20 h-9 text-center leading-tight"
                          style={{ backgroundColor: returnColor(w ? w.return_pct * 2 : null), color: "white" }}
                          title={
                            w
                              ? `${y}년 ${month}월 ${n}주차 (${w.start} ~ ${w.end}, 거래일 ${w.days}일): ${w.return_pct.toFixed(2)}%`
                              : "거래일 없음"
                          }
                        >
                          {w ? (
                            <>
                              <div>{w.return_pct.toFixed(1)}</div>
                              <div className="text-[9px] text-white/60">
                                {md(w.start)}{w.end !== w.start ? `~${md(w.end)}` : ""}
                              </div>
                            </>
                          ) : (
                            "-"
                          )}
                        </td>
                      );
                    })}
                    <td className="w-16 text-center pl-3 font-semibold" style={{ color: total >= 0 ? "#4ade80" : "#f87171" }}>
                      {total.toFixed(1)}
                    </td>
                  </tr>
                );
              })}
              <tr>
                <td className="text-right pr-2 pt-2 text-gray-400">평균</td>
                {summary.map((s, i) => (
                  <td key={i} className="text-center pt-2" style={{ color: (s.avg ?? 0) >= 0 ? "#4ade80" : "#f87171" }}>
                    {s.avg === null ? "-" : `${s.avg >= 0 ? "+" : ""}${s.avg.toFixed(2)}`}
                  </td>
                ))}
                <td />
              </tr>
              <tr>
                <td className="text-right pr-2 text-gray-400">상승확률</td>
                {summary.map((s, i) => (
                  <td key={i} className="text-center text-gray-200" title={`${s.n}개 연도`}>
                    {s.up === null ? "-" : `${s.up.toFixed(0)}%`}
                  </td>
                ))}
                <td />
              </tr>
            </tbody>
          </table>
        </div>
      )}
      <p className="text-[11px] text-gray-500 mt-2">
        주는 월요일 시작이며 달 경계에 걸친 주는 그 달에 속한 거래일만 셉니다 (칸 아래 날짜가 실제 구간).
        수익률은 직전 거래일 종가 대비입니다. 그래서 월 합계는 전월 말 대비이고, 위 표의 월 수익률(그 달 첫 종가 →
        마지막 종가)과 첫 거래일 하루치만큼 다를 수 있습니다. 주간 색은 ±7.5% 에서 가장 진해집니다.
      </p>
    </div>
  );
}
