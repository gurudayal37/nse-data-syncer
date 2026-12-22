import { NextResponse } from 'next/server'
import { getFnoSymbols } from '@/lib/fno'

export const dynamic = 'force-dynamic'

/** Current NSE F&O stock symbols. Used by <FnoProvider> to refresh prerendered pages. */
export async function GET() {
    const symbols = await getFnoSymbols()
    return NextResponse.json(
        { symbols },
        { headers: { 'Cache-Control': 'public, s-maxage=3600, stale-while-revalidate=86400' } },
    )
}
