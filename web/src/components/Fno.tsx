'use client'

import { createContext, useContext, useEffect, useMemo, useState } from 'react'

/**
 * F&O label for Indian (NSE) stocks.
 *
 * The root layout loads the current F&O symbol list once and hands it to
 * <FnoProvider>, so <FnoTag symbol="..."/> works on every page, server or
 * client. Pages that were prerendered at build time (the strategy pages)
 * would otherwise keep a build-time list, so the provider also refreshes it
 * from /api/fno after load.
 *
 * Use <FnoTag> only for NSE mainboard stocks: never for US stocks, ETFs,
 * indices or SME stocks, whose symbols can collide with an NSE F&O symbol.
 */
const FnoContext = createContext<Set<string>>(new Set())

export function FnoProvider({ symbols, children }: { symbols: string[]; children: React.ReactNode }) {
    const [list, setList] = useState(symbols)

    useEffect(() => {
        let cancelled = false
        fetch('/api/fno')
            .then(r => (r.ok ? r.json() : null))
            .then(d => {
                if (!cancelled && Array.isArray(d?.symbols) && d.symbols.length) setList(d.symbols)
            })
            .catch(() => {})
        return () => { cancelled = true }
    }, [])

    const set = useMemo(() => new Set(list), [list])
    return <FnoContext.Provider value={set}>{children}</FnoContext.Provider>
}

export function useIsFno(symbol: string | null | undefined): boolean {
    const set = useContext(FnoContext)
    return !!symbol && set.has(symbol)
}

/** Renders " (FNO)" when the stock is in the F&O segment, nothing otherwise. */
export function FnoTag({ symbol, className = '' }: { symbol: string | null | undefined; className?: string }) {
    if (!useIsFno(symbol)) return null
    return (
        <span
            title="In NSE F&O segment"
            className={`ml-1 whitespace-nowrap text-[0.85em] font-semibold text-violet-600 ${className}`}
        >
            (FNO)
        </span>
    )
}
