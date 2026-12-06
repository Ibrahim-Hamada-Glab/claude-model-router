import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { InsightsDto } from '../models';
import { FmtPipe } from '../fmt.pipe';
import { BarChart } from '../charts/bar-chart';

@Component({
  selector: 'app-overview-tab',
  imports: [FmtPipe, BarChart],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @let o = data().overview;
    <section class="kpis">
      <div class="kpi"><span>Tasks</span><b>{{ o.tasks }}</b></div>
      <div class="kpi"><span>Pass rate</span><b>{{ o.passRate | fmt: 'pct' }}</b></div>
      <div class="kpi"><span>First-pass rate</span><b>{{ o.firstPassRate | fmt: 'pct' }}</b><small>passed with no fix rounds</small></div>
      <div class="kpi"><span>Weighted score</span><b>{{ o.weightedScore | fmt: 'score' }}</b></div>
      <div class="kpi highlight"><span>Claude tokens saved (est.)</span><b>{{ o.claudeTokensSavedEstimate | fmt: 'int' }}</b>
        <small>{{ o.offloadedTasks }} tasks offloaded to non-Claude models</small></div>
      <div class="kpi"><span>Tokens used</span><b>{{ o.totalTokens | fmt: 'int' }}</b></div>
      <div class="kpi"><span>Implementer minutes</span><b>{{ o.totalMinutes | fmt: 'int' }}</b></div>
      <div class="kpi"><span>Quota fallback rate</span><b>{{ o.fallbackRate | fmt: 'pct' }}</b><small>sent to Claude Code: low agy quota</small></div>
      <div class="kpi"><span>Escalation rate</span><b>{{ o.escalationRate | fmt: 'pct' }}</b><small>moved up a size after weak scores</small></div>
      <div class="kpi"><span>Exploration tasks</span><b>{{ o.explorationTasks }}</b></div>
    </section>
    <div class="grid2">
      <section class="card"><h3>Tasks by model</h3><app-bar-chart [items]="byModel()" /></section>
      <section class="card">
        <h3>Results by repo</h3>
        <table>
          <thead><tr><th>Repo</th><th>Tasks</th><th>Pass rate</th><th>Avg score</th></tr></thead>
          <tbody>
            @for (r of data().repos; track r.repo) {
              <tr><td>{{ r.repo }}</td><td>{{ r.tasks }}</td><td>{{ r.passRate | fmt: 'pct' }}</td><td>{{ r.avgScore | fmt: 'score' }}</td></tr>
            } @empty { <tr><td colspan="4" class="muted">No data yet</td></tr> }
          </tbody>
        </table>
      </section>
    </div>
  `,
})
export class OverviewTab {
  readonly data = input.required<InsightsDto>();
  protected readonly byModel = computed(() =>
    this.data().overview.tasksByModel.map(c => ({ label: c.label, value: c.count })));
}
