import { ChangeDetectionStrategy, Component, computed, signal } from '@angular/core';
import { httpResource } from '@angular/common/http';
import { FiltersDto, InsightsDto } from './models';
import { OverviewTab } from './tabs/overview-tab';
import { ModelsTab } from './tabs/models-tab';
import { ReviewsTab } from './tabs/reviews-tab';
import { PlanningTab } from './tabs/planning-tab';
import { TrendsTab } from './tabs/trends-tab';

type Tab = 'overview' | 'models' | 'reviews' | 'planning' | 'trends';

@Component({
  selector: 'app-root',
  imports: [OverviewTab, ModelsTab, ReviewsTab, PlanningTab, TrendsTab],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    <header>
      <h1>Model router dashboard</h1>
      <div class="filters">
        <label>From <input type="date" [value]="from()" (change)="from.set(value($event))" /></label>
        <label>To <input type="date" [value]="to()" (change)="to.set(value($event))" /></label>
        <label>Repo
          <select (change)="repo.set(value($event))">
            <option value="">All</option>
            @for (r of filters.value()?.repos; track r) { <option [value]="r" [selected]="r === repo()">{{ r }}</option> }
          </select>
        </label>
        <label>Model
          <select (change)="model.set(value($event))">
            <option value="">All</option>
            @for (m of filters.value()?.models; track m) { <option [value]="m" [selected]="m === model()">{{ m }}</option> }
          </select>
        </label>
        <button type="button" (click)="reset()">Reset</button>
        <button type="button" (click)="reload()">Refresh</button>
      </div>
    </header>
    <nav class="tabs">
      @for (t of tabs; track t.id) {
        <button type="button" [class.active]="tab() === t.id" (click)="tab.set(t.id)">{{ t.label }}</button>
      }
    </nav>
    <main>
      @if (insights.error()) {
        <p class="error">Could not load insights from the API. Is the backend running and the scores file mounted?</p>
      } @else if (insights.value(); as data) {
        @switch (tab()) {
          @case ('overview') { <app-overview-tab [data]="data" /> }
          @case ('models') { <app-models-tab [data]="data" /> }
          @case ('reviews') { <app-reviews-tab [data]="data" /> }
          @case ('planning') { <app-planning-tab [data]="data" /> }
          @case ('trends') { <app-trends-tab [data]="data" /> }
        }
      } @else {
        <p class="muted">Loading...</p>
      }
    </main>
  `,
})
export class App {
  protected readonly tabs: { id: Tab; label: string }[] = [
    { id: 'overview', label: 'Overview' },
    { id: 'models', label: 'Models' },
    { id: 'reviews', label: 'Reviews' },
    { id: 'planning', label: 'Planning' },
    { id: 'trends', label: 'Trends' },
  ];
  protected readonly tab = signal<Tab>('overview');
  protected readonly from = signal('');
  protected readonly to = signal('');
  protected readonly repo = signal('');
  protected readonly model = signal('');

  private readonly query = computed(() => {
    const params: Record<string, string> = {};
    for (const [key, value] of Object.entries({ from: this.from(), to: this.to(), repo: this.repo(), model: this.model() })) {
      if (value) {
        params[key] = value;
      }
    }
    return params;
  });

  protected readonly filters = httpResource<FiltersDto>(() => '/api/filters');
  protected readonly insights = httpResource<InsightsDto>(() => ({ url: '/api/insights', params: this.query() }));

  protected value(event: Event): string {
    return (event.target as HTMLInputElement | HTMLSelectElement).value;
  }

  protected reset(): void {
    this.from.set('');
    this.to.set('');
    this.repo.set('');
    this.model.set('');
  }

  protected reload(): void {
    this.filters.reload();
    this.insights.reload();
  }
}
