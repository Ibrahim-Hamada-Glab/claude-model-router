import { ChangeDetectionStrategy, Component, input } from '@angular/core';
import { InsightsDto } from '../models';
import { FmtPipe, scoreColor } from '../fmt.pipe';
import { Heatmap } from '../charts/heatmap';

@Component({
  selector: 'app-models-tab',
  imports: [FmtPipe, Heatmap],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="card">
      <h3>Model performance by size</h3>
      <table>
        <thead>
          <tr><th>Size</th><th>Model</th><th>Tasks</th><th>Weighted score</th><th>First-pass</th>
            <th>Bugs / 100 lines</th><th>Scope drift</th><th>Avg min</th><th>Avg tokens</th><th>Lead time (min)</th></tr>
        </thead>
        <tbody>
          @for (m of data().models; track m.size + m.model) {
            <tr>
              <td>{{ m.size }}</td><td>{{ m.model }}</td><td>{{ m.tasks }}</td>
              <td><span class="pill" [style.background]="color(m.weightedScore)">{{ m.weightedScore | fmt: 'score' }}</span></td>
              <td>{{ m.firstPassRate | fmt: 'pct' }}</td><td>{{ m.bugsPer100Lines | fmt: 'dec' }}</td>
              <td>{{ m.scopeDriftRate | fmt: 'pct' }}</td><td>{{ m.avgMinutes | fmt: 'dec' }}</td>
              <td>{{ m.avgTokens | fmt: 'int' }}</td><td>{{ m.avgLeadMinutes | fmt: 'int' }}</td>
            </tr>
          } @empty { <tr><td colspan="10" class="muted">No data yet</td></tr> }
        </tbody>
      </table>
    </section>
    <section class="card"><h3>Score by work type</h3><app-heatmap [cells]="data().byWork" /></section>
    <section class="card"><h3>Score by tag</h3><app-heatmap [cells]="data().byTag" /></section>
    <section class="card">
      <h3>Exploration (candidate models)</h3>
      <table>
        <thead><tr><th>Size</th><th>Model</th><th>Tasks</th><th>Avg score</th></tr></thead>
        <tbody>
          @for (e of data().exploration; track e.size + e.model) {
            <tr><td>{{ e.size }}</td><td>{{ e.model }}</td><td>{{ e.tasks }}</td><td>{{ e.avgScore | fmt: 'score' }}</td></tr>
          } @empty { <tr><td colspan="4" class="muted">No candidate runs yet (add models to candidates in routing.json)</td></tr> }
        </tbody>
      </table>
    </section>
  `,
})
export class ModelsTab {
  readonly data = input.required<InsightsDto>();
  protected readonly color = scoreColor;
}
