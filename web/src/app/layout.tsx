import type { Metadata } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import "./globals.css";
import Navbar from "@/components/Navbar";
import { FnoProvider } from "@/components/Fno";
import { getFnoSymbols } from "@/lib/fno";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

const geistMono = Geist_Mono({
  variable: "--font-geist-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "Momentum App",
  description: "Systematic momentum investing for Indian equities — live rankings, backtested strategies, and research tools.",
};

export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const fnoSymbols = await getFnoSymbols();
  return (
    <html lang="en">
      <body
        className={`${geistSans.variable} ${geistMono.variable} antialiased`}
      >
        <FnoProvider symbols={fnoSymbols}>
          <Navbar />
          {children}
        </FnoProvider>
      </body>
    </html>
  );
}
