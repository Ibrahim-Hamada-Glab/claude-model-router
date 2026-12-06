import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { BarItem } from '../models';
import { FmtMode, formatValue } from '../fmt.pipe';

const ROW_HEIGHT = 26;
const LABEL_WIDTH = 190;
const BAR_WIDTH = 260;

/** Horizontal bar chart in plain SVG. */
@Component({
  selector: 'app-bar-chart',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (items().length) {
      <svg [attr.viewBox]="'0 0 ' + width + ' ' + height()" [attr.width]="width" [attr.height]="height()" role="img">
        @for (bar of bars(); track bar.label; let i = $index) {
          <text [attr.x]="labelWidth - 8" [attr.y]="i * rowHeight + 17" text-anchor="end" class="label">{{ bar.label }}</text>
          <rect [attr.x]="labelWidth" [attr.y]="i * rowHeight + 5" [attr.width]="bar.width" height="16" rx="3" [attr.fill]="color()" />
          <text [attr.x]="labelWidth + bar.width + 6" [attr.y]="i * rowHeight + 17" class="value">{{ bar.text }}</text>
        }
      </svg>
    } @else {
      <p class="muted">No data yet</p>
    }
  `,
  styles: `.label, .value { font-size: 12px; fill: var(--text); } .value { fill: var(--muted); }`,
})
export class BarChart {
  readonly items = input.required<BarItem[]>();
  readonly mode = input<FmtMode>('int');
  readonly color = input('var(--accent)');

  protected readonly rowHeight = ROW_HEIGHT;
  protected readonly labelWidth = LABEL_WIDTH;
  protected readonly width = LABEL_WIDTH + BAR_WIDTH + 70;
  protected readonly height = computed(() => this.items().length * ROW_HEIGHT + 6);
  protected readonly bars = computed(() => {
    const max = Math.max(...this.items().map(i => i.value), 0) || 1;
    return this.items().map(i => ({
      label: i.label,
      width: Math.max(2, (i.value / max) * BAR_WIDTH),
      text: formatValue(i.value, this.mode()),
    }));
  });
}
