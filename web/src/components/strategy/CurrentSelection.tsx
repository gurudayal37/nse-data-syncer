import { ListChecks } from 'lucide-react'
import picksData from '@/data/strategy_picks.json'
import { FnoTag } from '@/components/Fno'

// Top-of-page box shared by the India monthly momentum pages: the 15 stocks the strategy
// holds next month, ranked on the latest close (web/src/data/strategy_picks.json, written
// daily by scripts/generate_strategy_picks.py).

type PicksKey = 'momentum' | 'simple_momentum_high_cap' | 'simple_momentum_nifty' | 'momentum_nifty' | 'quick_momentum'

// none: no stop. circuit: GTT just inside the circuit limit (Momentum + Circuit Stop).
// close10: close 10% below entry sells at the next open, with a GTT at -15% for gaps.
type StopRule = 'none' | 'circuit' | 'close10'

interface Pick {
    rank: number
    symbol: string
    name: string
    market_cap_cr: number | null
    weighted_z: number | null
    band?: string | null
    stop_pct?: number | null
    last_close?: number | null
    stop_price_at_close?: number | null
    [key: `ret_${string}`]: number | null | undefined
}

interface PicksGroup {
    lookbacks?: string[]
    universe?: string
    universe_size?: number
    nifty_list?: string
    stocks: Pick[]
}

interface PicksFile {
    generated_at?: string
    as_of_date?: string
    universe?: string
    universe_size?: number
    picks?: Partial<Record<PicksKey, PicksGroup>>
}

const LOOKBACK_LABEL: Record<string, string> = { '1m': '1M', '3m': '3M', '6m': '6M', '1y': '1Y' }

function pct(v: number | null | undefined) {
    if (v == null) return <span className="text-gray-300">—</span>
    return (
        <span className={v >= 0 ? 'text-emerald-600' : 'text-red-500'}>
            {v >= 0 ? '+' : ''}{(v * 100).toFixed(1)}%
        </span>
    )
}

function rupees(v: number | null | undefined) {
    return v != null ? `₹${v.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—'
}

export default function CurrentSelection({ picksKey, stopRule = 'none' }: { picksKey: PicksKey; stopRule?: StopRule }) {
    const meta = picksData as PicksFile
    const picks = meta?.picks?.[picksKey]
    if (!picks?.stocks?.length) return null

    const lookbacks: string[] = picks.lookbacks ?? ['3m', '6m', '1y']
    const universe = picks.universe ?? meta.universe
    const universeSize = picks.universe_size ?? meta.universe_size
    const updated: string | undefined = meta.generated_at?.slice(0, 10)

    const th = 'px-4 py-2.5 text-right'
    const td = 'px-4 py-2.5 text-right text-xs font-mono'

    return (
        <div className="bg-white border border-emerald-200 rounded-xl shadow-sm mb-8 overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-3.5 bg-emerald-50 border-b border-emerald-100">
                <div className="flex items-center gap-2.5">
                    <ListChecks className="w-4.5 h-4.5 text-emerald-600" />
                    <span className="font-semibold text-emerald-900 text-sm">Current Month Selection</span>
                    <span className="text-xs text-emerald-600 bg-emerald-100 px-2 py-0.5 rounded-full font-medium">
                        Scores as of {meta.as_of_date}
                    </span>
                </div>
                <span className="text-[11px] text-emerald-500 font-mono">Updated {updated}</span>
            </div>
            <div className="overflow-x-auto">
                <table className="w-full text-sm">
                    <thead>
                        <tr className="bg-gray-50 text-[11px] font-semibold uppercase tracking-wider text-gray-500 border-b border-gray-100">
                            <th className="px-4 py-2.5 text-center w-10">#</th>
                            <th className="px-4 py-2.5 text-left">Symbol</th>
                            <th className="px-4 py-2.5 text-left">Name</th>
                            <th className={th}>Mkt Cap (Cr)</th>
                            {lookbacks.map(lb => <th key={lb} className={th}>{LOOKBACK_LABEL[lb]} Ret</th>)}
                            <th className={th}>Score (z)</th>
                            {stopRule === 'circuit' && <>
                                <th className={th}>Circuit</th>
                                <th className={th}>GTT Stop</th>
                                <th className={th}>Stop @ Last Close</th>
                            </>}
                            {stopRule === 'close10' && <>
                                <th className={th}>Last Close</th>
                                <th className={th}>Close Stop (−10%)</th>
                                <th className={th}>GTT (−15%)</th>
                            </>}
                        </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-50">
                        {picks.stocks.map((s) => (
                            <tr key={s.symbol} className="hover:bg-gray-50 transition-colors">
                                <td className="px-4 py-2.5 text-center text-gray-400 text-xs font-mono">{s.rank}</td>
                                <td className="px-4 py-2.5 font-bold text-gray-900 font-mono text-xs">{s.symbol}<FnoTag symbol={s.symbol} /></td>
                                <td className="px-4 py-2.5 text-gray-600 text-xs">{s.name}</td>
                                <td className={`${td} text-gray-600`}>
                                    {s.market_cap_cr != null ? `₹${s.market_cap_cr.toLocaleString('en-IN')}` : '—'}
                                </td>
                                {lookbacks.map(lb => (
                                    <td key={lb} className={`${td} font-semibold`}>{pct(s[`ret_${lb}`])}</td>
                                ))}
                                <td className={`${td} text-gray-700`}>
                                    {s.weighted_z != null ? (s.weighted_z > 0 ? '+' : '') + s.weighted_z.toFixed(3) : '—'}
                                </td>
                                {stopRule === 'circuit' && <>
                                    <td className={`${td} text-gray-600`}>
                                        {s.band == null ? '—' : s.band === 'No Band' ? 'None (F&O)' : `${s.band}%`}
                                    </td>
                                    <td className={`${td} font-semibold text-red-600`}>
                                        {s.stop_pct != null ? `−${s.stop_pct}%` : '—'}
                                    </td>
                                    <td className={`${td} text-gray-600`}>{rupees(s.stop_price_at_close)}</td>
                                </>}
                                {stopRule === 'close10' && <>
                                    <td className={`${td} text-gray-600`}>{rupees(s.last_close)}</td>
                                    <td className={`${td} text-red-600`}>{rupees(s.last_close != null ? s.last_close * 0.9 : null)}</td>
                                    <td className={`${td} text-red-600`}>{rupees(s.last_close != null ? s.last_close * 0.85 : null)}</td>
                                </>}
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>
            <div className="px-5 py-2.5 bg-gray-50 border-t border-gray-100 text-[11px] text-gray-400 space-y-1">
                <p>
                    Ranked within {universe} ({universeSize} stocks) on the latest close, with the same selection logic as the backtest.
                    Returns are plain price returns; the score divides each by the stock&apos;s volatility.
                    On the last trading day of the month this is next month&apos;s portfolio: buy at the open on the first trading day.
                </p>
                {(picksKey === 'simple_momentum_nifty' || picksKey === 'momentum_nifty') && picks.nifty_list && (
                    <p>Nifty Total Market list in force: {picks.nifty_list} (NSE&apos;s list is checked daily and saved whenever it changes).</p>
                )}
                {stopRule === 'circuit' && (
                    <p>
                        After buying, place a GTT sell at <strong>your buy price × (1 − GTT Stop)</strong>. &ldquo;Stop @ Last Close&rdquo; is only a guide from the latest close.
                        Circuit limits are from NSE&apos;s latest list as of {updated}; NSE can change a stock&apos;s limit, so check it on your broker before placing the GTT.
                    </p>
                )}
                {stopRule === 'close10' && (
                    <p>
                        Stops are set from <strong>your buy price</strong>: sell at the next open if a daily close is 10% or more below it, and keep a GTT sell at 15% below it for gap-downs.
                        The prices shown use the latest close only as a guide.
                    </p>
                )}
            </div>
        </div>
    )
}
