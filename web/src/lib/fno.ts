import { unstable_cache } from 'next/cache'
import prisma from '@/lib/prisma'

/**
 * NSE symbols of every stock currently in the F&O segment (stocks.is_fno,
 * kept current daily by scripts/sync_fno_stocks.py). About 220 short strings,
 * cached for an hour so the root layout doesn't query the DB on every request.
 */
export const getFnoSymbols = unstable_cache(
    async (): Promise<string[]> => {
        try {
            const rows = await prisma.stocks.findMany({
                where: { is_fno: true, nse_symbol: { not: null } },
                select: { nse_symbol: true },
            })
            return rows.map(r => r.nse_symbol as string).sort()
        } catch (err) {
            // Never break a page over a label: render without "(FNO)" instead.
            console.error('getFnoSymbols failed', err)
            return []
        }
    },
    ['fno-symbols'],
    { revalidate: 3600 },
)
