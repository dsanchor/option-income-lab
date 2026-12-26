import type { ProjectionReference } from "@/types/projection";

export function mergeHistoryBatch(previous: ProjectionReference | null, incoming: ProjectionReference): ProjectionReference {
  if (!previous?.history_loaded) return incoming;
  const existing = new Map(previous.holdings.map((row) => [row.security_id, row]));
  if (previous.history_year !== incoming.history_year || existing.size !== incoming.holdings.length ||
      incoming.holdings.some((row) => {
        const old = existing.get(row.security_id);
        return old?.provider_symbol !== row.provider_symbol
          || old == null
          || Math.abs(old.quantity - row.quantity) > Math.max(1e-8, Math.abs(row.quantity) * 1e-8);
      })) {
    throw new Error("Holdings changed while loading history. Refresh holdings and start again.");
  }
  return {
    ...incoming,
    holdings: incoming.holdings.map((row) => {
      const old = existing.get(row.security_id);
      return row.history_status === "pending" && old && old.history_status !== "pending"
        ? {
          ...row, annual: old.annual, annual_close: old.annual_close,
          growth: old.growth, error: old.error, history_status: old.history_status,
        }
        : row;
    }),
  };
}
