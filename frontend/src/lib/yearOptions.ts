export function yearOptions(
  availableYears: readonly number[],
  selectedYear = "",
  now = new Date(),
): number[] {
  const years = new Set(availableYears.filter((year) => Number.isInteger(year) && year >= 1 && year <= 9999));
  years.add(now.getFullYear());
  if (/^\d{4}$/.test(selectedYear) && Number(selectedYear) > 0) {
    years.add(Number(selectedYear));
  }
  return [...years].sort((a, b) => b - a);
}
