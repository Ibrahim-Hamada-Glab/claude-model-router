import { Pipe, PipeTransform } from '@angular/core';

export type FmtMode = 'pct' | 'score' | 'int' | 'dec';

/** Formats nullable numbers for tables: pct (0.82 -> 82%), score (0.82), int (12,300), dec (3.4). */
export function formatValue(value: number | null | undefined, mode: FmtMode): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '-';
  }
  switch (mode) {
    case 'pct': return `${Math.round(value * 100)}%`;
    case 'score': return value.toFixed(2);
    case 'int': return Math.round(value).toLocaleString('en-US');
    case 'dec': return value.toFixed(1);
  }
}

/** Score colour scale shared by tables and heatmaps (green >= 0.8, amber >= 0.6, red below). */
export function scoreColor(value: number | null | undefined): string {
  if (value === null || value === undefined) {
    return 'var(--empty)';
  }
  return value >= 0.8 ? 'var(--good)' : value >= 0.6 ? 'var(--warn)' : 'var(--bad)';
}

@Pipe({ name: 'fmt' })
export class FmtPipe implements PipeTransform {
  transform(value: number | null | undefined, mode: FmtMode = 'dec'): string {
    return formatValue(value, mode);
  }
}
