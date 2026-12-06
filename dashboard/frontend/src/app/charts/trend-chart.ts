import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { TrendDto } from '../models';

const WIDTH = 720;
const HEIGHT = 240;
const PAD = { left: 40, right: 16, top: 12, bottom: 36 };
const PALETTE = ['#3b6fd8', '#e07b39', '#2e9d6b', '#9c4fd1', '#c94a6a', '#3aa6b9'];

/** Weekly average score per model as SVG lines (y axis 0..1). */
@Component({
  selector: 'app-trend-chart',
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (weeks().length) {
      <svg [attr.viewBox]="'0 0 ' + width + ' ' + height" [attr.width]="width" [attr.height]="height" role="img">
        @for (tick of ticks; track tick) {
          <line [attr.x1]="pad.left" [attr.x2]="width - pad.right" [attr.y1]="y(tick)" [attr.y2]="y(tick)" class="grid" />
          <text [attr.x]="pad.left - 6" [attr.y]="y(tick) + 4" text-anchor="end" class="axis">{{ tick }}</text>
        }
        @for (week of weeks(); track week; let i = $index) {
          <text [attr.x]="x(i)" [attr.y]="height - 14" text-anchor="middle" class="axis">{{ week }}</text>
        }
        @for (line of lines(); track line.model) {
          <polyline [attr.points]="line.points" fill="none" [attr.stroke]="line.color" stroke-width="2" />
          @for (p of line.dots; track $index) {
            <circle [attr.cx]="p.x" [attr.cy]="p.y" r="3.5" [attr.fill]="line.color"><title>{{ p.title }}</title></circle>
          }
        }
      </svg>
      <div class="legend">
        @for (line of lines(); track line.model) {
          <span><i [style.background]="line.color"></i>{{ line.model }}</span>
        }
      </div>
    } @else {
      <p class="muted">No data yet</p>
    }
  `,
  styles: `
    .grid { stroke: var(--border); } .axis { font-size: 11px; fill: var(--muted); }
    .legend { display: flex; gap: 16px; flex-wrap: wrap; font-size: 12px; }
    .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; }
  `,
})
export class TrendChart {
  readonly points = input.required<TrendDto[]>();

  protected readonly width = WIDTH;
  protected readonly height = HEIGHT;
  protected readonly pad = PAD;
  protected readonly ticks = [0, 0.25, 0.5, 0.75, 1];
  protected readonly weeks = computed(() => [...new Set(this.points().map(p => p.week))].sort());
  protected readonly lines = computed(() => {
    const weeks = this.weeks();
    const models = [...new Set(this.points().map(p => p.model))].sort();
    return models.map((model, m) => {
      const dots = this.points()
        .filter(p => p.model === model && p.avgScore !== null)
        .map(p => ({
          x: this.x(weeks.indexOf(p.week)),
          y: this.y(p.avgScore!),
          title: `${model} ${p.week}: ${p.avgScore!.toFixed(2)} (n=${p.tasks})`,
        }))
        .sort((a, b) => a.x - b.x);
      return { model, color: PALETTE[m % PALETTE.length], dots, points: dots.map(d => `${d.x},${d.y}`).join(' ') };
    });
  });

  protected x(index: number): number {
    const span = Math.max(this.weeks().length - 1, 1);
    return PAD.left + (index / span) * (WIDTH - PAD.left - PAD.right);
  }

  protected y(score: number): number {
    return PAD.top + (1 - score) * (HEIGHT - PAD.top - PAD.bottom);
  }
}
