import { ChangeDetectionStrategy, Component, computed, input } from '@angular/core';
import { HeatCellDto } from '../models';
import { FmtPipe, scoreColor } from '../fmt.pipe';

/** Model x key grid coloured by weighted score; cell shows score and task count. */
@Component({
  selector: 'app-heatmap',
  imports: [FmtPipe],
  changeDetection: ChangeDetectionStrategy.OnPush,
  template: `
    @if (cells().length) {
      <table class="heatmap">
        <thead>
          <tr><th>Model</th>@for (key of keys(); track key) { <th>{{ key }}</th> }</tr>
        </thead>
        <tbody>
          @for (model of models(); track model) {
            <tr>
              <td class="name">{{ model }}</td>
              @for (key of keys(); track key) {
                @let cell = lookup().get(model + '|' + key);
                <td [style.background]="color(cell?.weightedScore)" [title]="(cell?.tasks ?? 0) + ' tasks'">
                  @if (cell) { {{ cell.weightedScore | fmt: 'score' }} <small>n={{ cell.tasks }}</small> }
                </td>
              }
            </tr>
          }
        </tbody>
      </table>
    } @else {
      <p class="muted">No data yet</p>
    }
  `,
  styles: `
    .heatmap td:not(.name) { text-align: center; color: #fff; min-width: 72px; }
    .heatmap small { opacity: .8; margin-left: 2px; }
  `,
})
export class Heatmap {
  readonly cells = input.required<HeatCellDto[]>();

  protected readonly models = computed(() => [...new Set(this.cells().map(c => c.model))].sort());
  protected readonly keys = computed(() => [...new Set(this.cells().map(c => c.key))].sort());
  protected readonly lookup = computed(() => new Map(this.cells().map(c => [c.model + '|' + c.key, c])));
  protected readonly color = scoreColor;
}
