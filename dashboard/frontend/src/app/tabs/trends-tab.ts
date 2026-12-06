import { ChangeDetectionStrategy, Component, input } from '@angular/core';
import { InsightsDto } from '../models';
import { TrendChart } from '../charts/trend-chart';

@Component({
  selector: 'app-trends-tab',
  imports: [TrendChart],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <section class="card">
      <h3>Weekly average score per model</h3>
      <p class="muted">A sudden drop usually means a provider shipped a model update; check its recent reviews.</p>
      <app-trend-chart [points]="data().trends" />
    </section>
  `,
})
export class TrendsTab {
  readonly data = input.required<InsightsDto>();
}
