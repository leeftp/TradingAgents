// SPDX-License-Identifier: Apache-2.0
/**
 * moomoo OpenD as a provider (jitomini addition): quotes and daily price history, read through the
 * local read-only bridge `web/opend_bridge.py`, which holds a quote context only and never a trade
 * context. Enabled when MOOMOO_BRIDGE_URL is set.
 *
 * Listings: a bare ticker or a US venue is `US.<symbol>`; XHKG is `HK.<5 digits>`; XTKS is
 * `JP.<code>`. Anything else is said to be unsupported so the next provider is asked. Every failure
 * of this source is one the router passes on (never `no_data`): OpenD answers "no data" for listings
 * the account has no quote rights for, which another source may still cover.
 */

import { addDays, errorText } from "../../contracts/index.js";
import type { Call, DailyBar, DailyBars, DataProvider, Instrument, Quote } from "../capabilities.js";
import { DataError } from "../errors.js";
import { parseInstrument } from "../instrument-key.js";

const NAME = "moomoo OpenD";
const REQUEST_MS = 20_000;
const US_VENUES = new Set(["XNAS", "XNYS", "ARCX", "BATS", "XASE"]);

/** Each market's zone, currency, venue and the local time its regular session has closed by. */
const MARKETS: Record<string, { zone: string; currency: string; venue: string; closed: string }> = {
  US: { zone: "America/New_York", currency: "USD", venue: "US (moomoo)", closed: "16:15" },
  HK: { zone: "Asia/Hong_Kong", currency: "HKD", venue: "HKEX (moomoo)", closed: "16:15" },
  JP: { zone: "Asia/Tokyo", currency: "JPY", venue: "TSE (moomoo)", closed: "15:45" },
};

type Snapshot = {
  code: string;
  name?: string | null;
  update_time?: string | null;
  last_price?: number | null;
  open_price?: number | null;
  high_price?: number | null;
  low_price?: number | null;
  prev_close_price?: number | null;
  volume?: number | null;
  highest52weeks_price?: number | null;
  lowest52weeks_price?: number | null;
  total_market_val?: number | null;
  pe_ratio?: number | null;
  pe_ttm_ratio?: number | null;
  pb_ratio?: number | null;
};
type Kline = {
  code: string;
  name?: string | null;
  bars: {
    date: string;
    open?: number | null;
    high?: number | null;
    low?: number | null;
    close?: number | null;
    volume?: number | null;
  }[];
};

/** The moomoo code for an instrument key, or an unsupported error. */
export function moomooCode(key: string): string {
  const { kind, id } = parseInstrument(key);
  if (kind !== "security")
    throw new DataError("unsupported", `${NAME} serves listed securities only, not ${key}`, { source: NAME });
  // Yahoo's spelling, as a model may write it: 0700.HK, 7203.T.
  const hk = /^(\d{1,5})\.HK$/.exec(id);
  if (hk) return `HK.${(hk[1] as string).padStart(5, "0")}`;
  const jp = /^(\d{4}[A-Z0-9]?)\.T$/.exec(id);
  if (jp) return `JP.${jp[1]}`;
  if (/\.(L|TO|NS|BO|DE|PA|AX|SS|SZ|KS|TW)$/.test(id)) {
    throw new DataError("unsupported", `${NAME} has no code for ${id}`, { source: NAME });
  }
  const [mic, symbol] = id.includes(":") ? (id.split(":", 2) as [string, string]) : [undefined, id];
  if (!mic || US_VENUES.has(mic)) return `US.${symbol}`;
  if (mic === "XHKG" && /^\d+$/.test(symbol)) return `HK.${symbol.padStart(5, "0")}`;
  if (mic === "XTKS" && /^\d{4}[A-Z0-9]?$/.test(symbol)) return `JP.${symbol}`;
  throw new DataError("unsupported", `${NAME} has no code for ${id}`, { source: NAME });
}

export function moomooProvider(options: {
  baseUrl: string;
  fetch?: typeof globalThis.fetch;
  now?: () => Date;
}) {
  const base = options.baseUrl.replace(/\/+$/, "");
  const fetchImpl = options.fetch ?? fetch;
  const now = options.now ?? (() => new Date());

  const get = async <T>(path: string, signal?: AbortSignal): Promise<T> => {
    const deadline = AbortSignal.timeout(REQUEST_MS);
    let response: Response;
    try {
      response = await fetchImpl(`${base}${path}`, {
        signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
      });
    } catch (cause) {
      throw new DataError("unavailable", `${NAME} bridge could not be reached (${errorText(cause)})`, {
        source: NAME,
      });
    }
    const body = (await response.json().catch(() => ({}))) as { error?: string } & T;
    if (response.ok) return body;
    const text = body.error ?? `HTTP ${response.status}`;
    if (/quota|额度|限额|上限/i.test(text))
      throw new DataError("quota", `${NAME}: ${text}`, { source: NAME });
    if (/frequen|频率|too many/i.test(text))
      throw new DataError("rate_limited", `${NAME}: ${text}`, { source: NAME });
    // No rights, unknown code, OpenD down: let the next source try.
    throw new DataError(response.status === 503 ? "unavailable" : "unsupported", `${NAME}: ${text}`, {
      source: NAME,
    });
  };

  const single = async (key: string, call?: Call): Promise<Quote> => {
    const code = moomooCode(key);
    const answer = await get<{ quotes: Snapshot[]; errors: { code: string; message: string }[] }>(
      `/snapshot?codes=${encodeURIComponent(code)}`,
      call?.signal,
    );
    const snap = answer.quotes[0];
    if (!snap || !Number.isFinite(snap.last_price)) {
      throw new DataError("unsupported", `${NAME}: ${answer.errors[0]?.message ?? `no quote for ${code}`}`, {
        source: NAME,
      });
    }
    return quoteOf(snap, now());
  };

  const daily = async (
    key: string,
    window: { from: string; to: string },
    signal?: AbortSignal,
  ): Promise<DailyBars> => {
    const code = moomooCode(key);
    // A week past `to` shows whether its last session is final (a later one exists).
    const answer = await get<Kline>(
      `/kline?code=${encodeURIComponent(code)}&start=${window.from}&end=${addDays(window.to, 8)}`,
      signal,
    );
    return barsOf(answer, window, now());
  };

  return {
    name: NAME,
    capabilities: {
      quotes: {
        quote: single,
        many: async (keys, call?) => {
          const answers = await Promise.allSettled(keys.map((key) => single(key, call)));
          const first = answers[0];
          if (first?.status === "rejected" && answers.every((answer) => answer.status === "rejected"))
            throw first.reason;
          return {
            quotes: answers.flatMap((answer, i) =>
              answer.status === "fulfilled" ? [{ instrument: keys[i] as string, quote: answer.value }] : [],
            ),
            errors: answers.flatMap((answer, i) =>
              answer.status === "rejected"
                ? [
                    {
                      instrument: keys[i] as string,
                      message: errorText(answer.reason),
                      ...(answer.reason instanceof DataError ? { kind: answer.reason.kind } : {}),
                    },
                  ]
                : [],
            ),
          };
        },
      },
      priceHistory: {
        daily: (key, window, call?) => daily(key, window, call?.signal),
        dailyPair: async ([first, second], window, call?) => [
          await daily(first, window, call?.signal),
          await daily(second, window, call?.signal),
        ],
      },
    },
  } satisfies DataProvider;
}

function marketOf(code: string) {
  return MARKETS[code.split(".", 1)[0] ?? ""] ?? (MARKETS.US as (typeof MARKETS)[string]);
}

function instrumentOf(code: string, name: string | null | undefined): Instrument {
  const market = marketOf(code);
  return { key: code, name: name ?? code, venue: market.venue, currency: market.currency };
}

/** "YYYY-MM-DD" and "HH:MM" at `zone`. */
function local(instant: Date, zone: string): { date: string; time: string } {
  const date = new Intl.DateTimeFormat("en-CA", { timeZone: zone }).format(instant);
  const time = new Intl.DateTimeFormat("en-GB", {
    timeZone: zone,
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(instant);
  return { date, time };
}

export function quoteOf(snap: Snapshot, now: Date): Quote {
  const market = marketOf(snap.code);
  const price = snap.last_price ?? null;
  const prev = snap.prev_close_price ?? null;
  const change = price !== null && prev ? price - prev : null;
  const sessionDate = snap.update_time ? snap.update_time.slice(0, 10) : null;
  const today = local(now, market.zone);
  const open = sessionDate === today.date && today.time < market.closed;
  return {
    instrument: instrumentOf(snap.code, snap.name),
    quote_kind: open ? "last" : "last_close",
    price,
    price_basis: "as traded",
    price_time: snap.update_time ? `${snap.update_time} (${market.zone})` : null,
    session_date: sessionDate,
    market_state: open ? "regular" : "closed",
    previous_close: prev,
    change,
    change_percent: change !== null && prev ? (change / prev) * 100 : null,
    day: {
      open: snap.open_price ?? null,
      high: snap.high_price ?? null,
      low: snap.low_price ?? null,
      volume: snap.volume ?? null,
    },
    range_52w: { low: snap.lowest52weeks_price ?? null, high: snap.highest52weeks_price ?? null },
    market_cap: snap.total_market_val ?? null,
  } as Quote;
}

export function barsOf(answer: Kline, { from, to }: { from: string; to: string }, now: Date): DailyBars {
  const market = marketOf(answer.code);
  const today = local(now, market.zone);
  // The session under way is not a daily bar yet.
  const all = answer.bars.filter((bar) => !(bar.date === today.date && today.time < market.closed));
  const latest = all.at(-1)?.date;
  let left = 0;
  const shown: DailyBar[] = [];
  for (const bar of all) {
    if (bar.date < from || bar.date > to) continue;
    if (!Number.isFinite(bar.close) || bar.close === 0) {
      left++;
      continue;
    }
    shown.push({
      date: bar.date,
      open: bar.open ?? null,
      high: bar.high ?? null,
      low: bar.low ?? null,
      close: bar.close as number,
      volume: bar.volume ?? null,
      revision: latest !== undefined && bar.date < latest ? "final" : "provisional",
    });
  }
  return {
    instrument: instrumentOf(answer.code, answer.name),
    // moomoo's forward adjustment (前复权) folds splits and dividends into earlier prices.
    price_basis: "split_dividend_adjusted",
    bars: shown,
    coverage: {
      from: shown[0]?.date ?? null,
      through: shown.at(-1)?.date ?? null,
      complete: null,
      missing_sessions: left,
    },
    earlier_end: (shown[0]?.date ?? from) > from ? null : addDays(from, -1),
  };
}
