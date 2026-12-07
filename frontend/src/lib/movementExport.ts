export interface MovementExport {
  filename: string;
  csv: string;
  count: number;
  matched_count: number;
  linked_added_count: number;
  completed_groups: Array<{ kind: string; id: string; added_count: number }>;
  scope: string;
}

export interface MovementExportFilter {
  account_id?: string;
  txn_type?: string;
  date_from?: string;
  date_to?: string;
  symbol_query?: string;
}

/** Export is one complete server operation, never a loop over browser pages. */
export async function prepareMovementExport(
  scope: "all" | "filtered",
  filter: MovementExportFilter = {},
): Promise<MovementExport> {
  const params = new URLSearchParams({ scope });
  if (scope === "filtered") {
    for (const [key, value] of Object.entries(filter)) {
      if (value) params.set(key, value);
    }
  }
  const response = await fetch(`/api/portfolio/movements/export?${params}`, {
    headers: { Accept: "application/json" },
    cache: "no-store",
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail ?? data.error ?? "Export failed");
  if (
    typeof data.csv !== "string" || !data.csv.startsWith("\ufeffmovements_version;") ||
    !Number.isSafeInteger(data.count) || data.count < 0 ||
    !Number.isSafeInteger(data.matched_count) || data.matched_count < 0 ||
    !Number.isSafeInteger(data.linked_added_count) || data.linked_added_count < 0 ||
    data.count !== data.matched_count + data.linked_added_count ||
    !Array.isArray(data.completed_groups)
  ) {
    throw new Error("Incomplete export response. No file was downloaded.");
  }
  return data as MovementExport;
}

export function downloadMovementExport(result: MovementExport): void {
  const url = URL.createObjectURL(new Blob([result.csv], { type: "text/csv;charset=utf-8" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "movements-v1.csv";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
