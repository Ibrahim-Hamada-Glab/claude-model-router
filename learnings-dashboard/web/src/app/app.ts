import { Component, computed, signal } from '@angular/core';
import { DatePipe, PercentPipe } from '@angular/common';
import { httpResource } from '@angular/common/http';
import { Dashboard, Outcome, RecordUsage } from './models';

const OUTCOMES: Outcome[] = ['success', 'partial', 'failure'];
const ALL = '';

type OutcomeCounts = Record<Outcome, number>;

const usageKey = (repo: string, id: string) => `${repo}/${id}`;

@Component({
  selector: 'app-root',
  imports: [DatePipe, PercentPipe],
  templateUrl: './app.html',
  styleUrl: './app.css',
})
export class App {
  protected readonly outcomes = OUTCOMES;
  protected readonly data = httpResource<Dashboard>(() => '/api/learnings');

  protected readonly repo = signal(ALL);
  protected readonly taskType = signal(ALL);
  protected readonly outcome = signal(ALL);

  private readonly records = computed(() => this.data.value()?.records ?? []);
  protected readonly repos = computed(() => unique(this.records().map((r) => r.repo)));
  protected readonly taskTypes = computed(() => unique(this.records().map((r) => r.record.taskType)));

  protected readonly filtered = computed(() =>
    this.records().filter(
      (r) =>
        matches(this.repo(), r.repo) &&
        matches(this.taskType(), r.record.taskType) &&
        matches(this.outcome(), r.record.outcome),
    ),
  );

  protected readonly stats = computed(() =>
    (this.data.value()?.stats ?? []).filter(
      (s) => matches(this.repo(), s.repo) && matches(this.taskType(), s.taskType),
    ),
  );

  private readonly usageByRecord = computed(
    () => new Map((this.data.value()?.usage ?? []).map((u) => [usageKey(u.repo, u.id), u])),
  );

  protected readonly repoUsage = computed(() =>
    (this.data.value()?.repoUsage ?? []).filter((u) => matches(this.repo(), u.repo)),
  );

  protected readonly pruneCandidates = computed(() =>
    this.filtered()
      .map((r) => ({ r, u: this.usage(r.repo, r.record.id) }))
      .filter((x) => x.u?.pruneCandidate),
  );

  protected readonly usageTotals = computed(() => {
    const usage = this.repoUsage();
    const recalls = usage.reduce((n, u) => n + u.recalls, 0);
    const hits = usage.reduce((n, u) => n + u.hits, 0);
    return { recalls, hits, hitRate: recalls ? hits / recalls : 0 };
  });

  protected usage(repo: string, id: string): RecordUsage | undefined {
    return this.usageByRecord().get(usageKey(repo, id));
  }

  protected readonly totals = computed(() => {
    const records = this.filtered();
    return {
      records: records.length,
      failures: records.filter((r) => r.record.outcome === 'failure').length,
      confirmed: records.filter((r) => r.record.humanConfirmed).length,
      flagged: this.stats().filter((s) => s.flagged).length,
    };
  });

  protected readonly repoBars = computed(() => {
    const byRepo = new Map<string, OutcomeCounts>();
    for (const r of this.filtered()) {
      const counts = byRepo.get(r.repo) ?? { success: 0, partial: 0, failure: 0 };
      counts[r.record.outcome]++;
      byRepo.set(r.repo, counts);
    }
    const max = Math.max(1, ...[...byRepo.values()].map(sum));
    return [...byRepo]
      .map(([repo, counts]) => ({
        repo,
        counts,
        total: sum(counts),
        widths: OUTCOMES.map((o) => (counts[o] / max) * 100),
      }))
      .sort((a, b) => b.total - a.total);
  });

  protected select(target: EventTarget | null): string {
    return (target as HTMLSelectElement).value;
  }
}

function unique(values: string[]): string[] {
  return [...new Set(values)].sort();
}

function matches(filter: string, value: string): boolean {
  return filter === ALL || filter === value;
}

function sum(counts: OutcomeCounts): number {
  return counts.success + counts.partial + counts.failure;
}
