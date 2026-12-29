import { PrismaClient } from '@prisma/client'
const prisma = new PrismaClient()

async function main() {
  const stock = await prisma.stocks.findUnique({
    where: { nse_symbol: 'WELCORP' },
    include: { stock_performance: true }
  })
  console.dir(stock, { depth: null })
}

main()
  .catch(console.error)
  .finally(() => prisma.$disconnect())
