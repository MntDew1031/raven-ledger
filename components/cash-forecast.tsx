"use client";

import { CalendarClock, TrendingDown, Wallet } from "lucide-react";
import { useEffect, useState } from "react";
import {
  Area,
  AreaChart,
  ReferenceDot,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { apiFetch } from "@/lib/api";
import { currency } from "@/lib/format";

type Event = {
  kind: "income" | "bill";
  label: string;
  amount: string;
  date?: string;
};

type Forecast = {
  as_of_date?: string;
  basis_notice?: string;
  stale_patterns_excluded?: number;
  balance: string;
  safe_to_spend: string;
  next_payday: string | null;
  days_until_payday: number | null;
  committed_before_payday: string;
  bills_before_payday: Event[];
  low_point: { date: string; balance: string };
  timeline: { date: string; balance: string; events: Event[] }[];
  has_income_sources: boolean;
  has_bills: boolean;
};

function shortDate(value: string): string {
  const parsed = new Date(`${value}T12:00:00`);
  if (Number.isNaN(parsed.getTime())) return value;
  return parsed.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

export function CashForecast({
  days = 60,
  refreshKey = 0,
}: {
  days?: number;
  refreshKey?: number;
}) {
  const [data, setData] = useState<Forecast | null>(null);
  const [error, setError] = useState("");
  const [loadedRequest, setLoadedRequest] = useState("");
  const requestKey = `${days}:${refreshKey}`;

  useEffect(() => {
    let cancelled = false;
    apiFetch<Forecast>(`/forecast?days=${days}`)
      .then((result) => {
        if (!cancelled) {
          setData(result);
          setError("");
          setLoadedRequest(requestKey);
        }
      })
      .catch((cause: unknown) => {
        if (!cancelled) {
          setLoadedRequest(requestKey);
          setError(
            cause instanceof Error
              ? cause.message
              : "Could not load the forecast",
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [days, refreshKey, requestKey]);

  if (loadedRequest !== requestKey)
    return (
      <article className="panel forecast-panel">
        <h2>Cash forecast</h2>
        <p className="subtle" role="status">
          Loading cash estimate…
        </p>
      </article>
    );
  if (error)
    return (
      <article className="panel forecast-panel">
        <h2>Cash forecast</h2>
        <p className="negative" role="alert">
          {error}
        </p>
      </article>
    );
  if (!data) return null;

  const safe = Number(data.safe_to_spend);
  const low = Number(data.low_point.balance);
  const chart = data.timeline.map((point) => ({
    date: point.date,
    balance: Number(point.balance),
  }));
  const lowIndex = data.timeline.findIndex(
    (point) => point.date === data.low_point.date,
  );

  if (!data.has_income_sources && !data.has_bills) {
    return (
      <article className="panel forecast-panel">
        <div className="settings-card-heading">
          <h2>Before-payday cash estimate</h2>
          <p className="subtle">
            No current income or bill schedule is available. Add income on the{" "}
            <a href="/budgets">Budget page</a> and review detected bills in{" "}
            <a href="/automation">Automation</a> to build a cash estimate.
          </p>
          {Boolean(data.stale_patterns_excluded) && (
            <p className="subtle">
              {data.stale_patterns_excluded} stale bill patterns were excluded.
            </p>
          )}
        </div>
      </article>
    );
  }

  return (
    <article className="panel forecast-panel">
      <div className="forecast-headline">
        <span className={`forecast-icon${safe < 0 ? " over" : ""}`}>
          <Wallet size={20} />
        </span>
        <div>
          <small>
            Before-payday cash estimate
            {data.days_until_payday !== null
              ? ` for ${data.days_until_payday} more day${data.days_until_payday === 1 ? "" : "s"}`
              : ""}
          </small>
          <strong className={safe < 0 ? "negative" : ""}>
            {currency(safe)}
          </strong>
          <p className="subtle">
            {currency(Number(data.balance))} in recorded cash
            {Number(data.committed_before_payday) < 0
              ? ` minus ${currency(Math.abs(Number(data.committed_before_payday)))} in estimated recurring bills`
              : ""}
            {data.next_payday ? ` before ${shortDate(data.next_payday)}` : ""}.
            {/* No incoming money is counted: being told you have less than you
                do is an annoyance, being told you have more is an overdraft. */}
            {data.next_payday ? " Your next pay is not counted in this." : ""}
          </p>
        </div>
      </div>

      {data.bills_before_payday.length > 0 && (
        <ul className="forecast-bills">
          {data.bills_before_payday.map((bill, index) => (
            <li key={`${bill.label}-${index}`}>
              <span>{bill.label}</span>
              <small>{bill.date ? shortDate(bill.date) : ""}</small>
              <strong>{currency(Number(bill.amount))}</strong>
            </li>
          ))}
        </ul>
      )}

      <div className="forecast-chart-heading">
        <span>
          <CalendarClock size={13} /> Next {days} days · estimated
        </span>
        <span className={low < 0 ? "negative" : ""}>
          <TrendingDown size={13} /> Lowest {currency(low)} on{" "}
          {shortDate(data.low_point.date)}
        </span>
      </div>

      <p className="subtle forecast-note">
        {data.as_of_date ? `As of ${shortDate(data.as_of_date)}. ` : ""}
        {data.basis_notice ??
          "Uses recorded cash and known recurring estimates, not every future purchase. Check bank balances and upcoming obligations before spending."}
        {data.stale_patterns_excluded
          ? ` ${data.stale_patterns_excluded} stale bill patterns excluded.`
          : ""}
      </p>

      <div className="forecast-chart">
        <ResponsiveContainer height={170} width="100%">
          <AreaChart
            data={chart}
            margin={{ top: 6, right: 6, bottom: 0, left: 0 }}
          >
            <defs>
              <linearGradient id="forecastFill" x1="0" x2="0" y1="0" y2="1">
                <stop
                  offset="0%"
                  stopColor="var(--accent)"
                  stopOpacity={0.35}
                />
                <stop
                  offset="100%"
                  stopColor="var(--accent)"
                  stopOpacity={0.02}
                />
              </linearGradient>
            </defs>
            <XAxis
              axisLine={false}
              dataKey="date"
              interval="preserveStartEnd"
              minTickGap={44}
              tick={{ fontSize: 11 }}
              tickFormatter={shortDate}
              tickLine={false}
            />
            <YAxis
              axisLine={false}
              tick={{ fontSize: 11 }}
              tickFormatter={(value: number) =>
                Math.abs(value) >= 1000
                  ? `$${Math.round(value / 1000)}k`
                  : `$${Math.round(value)}`
              }
              tickLine={false}
              width={40}
            />
            <Tooltip
              formatter={(value) => currency(Number(value))}
              labelFormatter={(label) => shortDate(String(label))}
            />
            <Area
              dataKey="balance"
              fill="url(#forecastFill)"
              stroke="var(--accent)"
              strokeWidth={2}
              type="monotone"
            />
            {lowIndex >= 0 && (
              // The number that actually answers "can we afford this" — almost
              // never today's balance.
              <ReferenceDot
                fill={low < 0 ? "var(--red)" : "var(--orange)"}
                r={4}
                stroke="var(--panel)"
                strokeWidth={2}
                x={data.low_point.date}
                y={low}
              />
            )}
          </AreaChart>
        </ResponsiveContainer>
      </div>

      {!data.has_bills && (
        <p className="subtle forecast-note">
          No recurring bills detected yet, so this line only reflects your pay.
          Raven finds bills after it has seen each one a few times.
        </p>
      )}
    </article>
  );
}
