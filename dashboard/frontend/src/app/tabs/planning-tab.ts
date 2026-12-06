import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { InsightsDto, SIZES } from '../models';
import { FmtPipe } from '../fmt.pipe';

@Component({
  selector: 'app-planning-tab',
  imports: [FmtPipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="card">
      <h3>Planner calibration</h3>
      <table>
        <thead><tr><th>Planned size</th><th>Tasks</th><th>Avg files</th><th>File limit</th><th>Avg lines</th><th>Avg fix rounds</th><th></th></tr></thead>
        <tbody>
          @for (c of data().calibration; track c.plannedSize) {
            <tr [class.flag]="c.underestimated">
              <td>{{ c.plannedSize }}</td><td>{{ c.tasks }}</td><td>{{ c.avgFiles | fmt: 'dec' }}</td><td>{{ c.fileLimit ?? '-' }}</td>
              <td>{{ c.avgLines | fmt: 'int' }}</td><td>{{ c.avgRounds | fmt: 'dec' }}</td>
              <td>{{ c.underestimated ? 'Underestimated' : '' }}</td>
            </tr>
          } @empty { <tr><td colspan="7" class="muted">No data yet</td></tr> }
        </tbody>
      </table>
    </section>
    <section class="card">
      <h3>Planned vs actual size</h3>
      <p class="muted">Actual size from files changed, using the router's size file limits. The diagonal is a correct estimate.</p>
      <table class="matrix">
        <thead><tr><th>Planned \\ Actual</th>@for (a of sizes; track a) { <th>{{ a }}</th> }</tr></thead>
        <tbody>
          @for (p of sizes; track p) {
            <tr>
              <td class="name">{{ p }}</td>
              @for (a of sizes; track a) {
                @let n = counts().get(p + '|' + a) ?? 0;
                <td [class.diag]="p === a" [class.off]="p !== a && n > 0">{{ n || '' }}</td>
              }
            </tr>
          }
        </tbody>
      </table>
    </section>
  `,
  styles: `
    .matrix td:not(.name) { text-align: center; min-width: 56px; }
    .matrix .diag { background: color-mix(in srgb, var(--good) 18%, transparent); }
    .matrix .off { background: color-mix(in srgb, var(--warn) 30%, transparent); font-weight: 600; }
    tr.flag td { color: var(--bad); }
  `,
})
export class PlanningTab {
  readonly data = input.required<InsightsDto>();
  protected readonly sizes = SIZES;
  protected readonly counts = computed(() =>
    new Map(this.data().sizeMatrix.map(c => [c.plannedSize + '|' + c.actualSize, c.tasks])));
}
