export function spreadInBps(bestBid: unknown, bestAsk: unknown): number | null {
  if (bestBid === undefined || bestAsk === undefined) {
    return null;
  }

  const bid = Number(bestBid);
  const ask = Number(bestAsk);

  return ((ask - bid) / ((ask + bid) / 2)) * 10_000;
}
