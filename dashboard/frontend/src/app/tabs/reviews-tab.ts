import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { InsightsDto } from '../models';
import { FmtPipe } from '../fmt.pipe';
import { BarChart } from '../charts/bar-chart';

@Component({
  selector: 'app-reviews-tab',
  imports: [FmtPipe, BarChart],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="card">
      <h3>First-pass reviewer precision</h3>
      <p class="muted">Share of a reviewer's findings the Claude verifier confirmed. Low precision means noisy reviews.</p>
      <app-bar-chart [items]="precision()" mode="pct" color="var(--good)" />
    </section>
    <section class="card">
      <table>
        <thead>
          <tr><th>Reviewer</th><th>Reviews</th><th>Findings raised</th><th>Confirmed</th><th>Rejected</th>
            <th>Precision</th><th>Avg checklist NOT MET</th></tr>
        </thead>
        <tbody>
          @for (r of data().reviewers; track r.reviewer) {
            <tr><td>{{ r.reviewer }}</td><td>{{ r.reviews }}</td><td>{{ r.firstPassFindings }}</td><td>{{ r.confirmed }}</td>
              <td>{{ r.rejected }}</td><td>{{ r.precision | fmt: 'pct' }}</td><td>{{ r.avgChecklistNotMet | fmt: 'dec' }}</td></tr>
          } @empty { <tr><td colspan="7" class="muted">No reviews recorded yet</td></tr> }
        </tbody>
      </table>
    </section>
  `,
})
export class ReviewsTab {
  readonly data = input.required<InsightsDto>();
  protected readonly precision = computed(() => this.data().reviewers
    .filter(r => r.precision !== null)
    .map(r => ({ label: r.reviewer, value: r.precision! })));
}
