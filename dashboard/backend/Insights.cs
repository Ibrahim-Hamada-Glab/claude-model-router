using System.Globalization;

namespace ModelRouter.Dashboard.Api;

public sealed record InsightsQuery(DateOnly? From, DateOnly? To, string? Repo, string? Model)
{
    public IReadOnlyList<ScoreRecord> Apply(IEnumerable<ScoreRecord> records) => records
        .Where(r => From is null || r.Date >= From)
        .Where(r => To is null || r.Date <= To)
        .Where(r => string.IsNullOrEmpty(Repo) || r.Repo == Repo)
        .Where(r => string.IsNullOrEmpty(Model) || r.Model == Model)
        .ToList();
}

public sealed record FiltersDto(List<string> Repos, List<string> Models, DateOnly From, DateOnly To);

public sealed record CountDto(string Label, int Count);

public sealed record OverviewDto(
    int Tasks, double? PassRate, double? FirstPassRate, double? WeightedScore, double TotalTokens, double TotalMinutes,
    double ClaudeTokensSavedEstimate, int OffloadedTasks, double? FallbackRate, double? EscalationRate,
    int ExplorationTasks, List<CountDto> TasksByModel);

public sealed record ModelRowDto(
    string Size, string Model, int Tasks, double? WeightedScore, double? FirstPassRate, double? BugsPer100Lines,
    double? ScopeDriftRate, double? AvgMinutes, double? AvgTokens, double? AvgLeadMinutes);

public sealed record HeatCellDto(string Model, string Key, int Tasks, double? WeightedScore);

public sealed record ReviewerDto(
    string Reviewer, int Reviews, int FirstPassFindings, int Confirmed, int Rejected, double? Precision,
    double? AvgChecklistNotMet);

public sealed record CalibrationDto(
    string PlannedSize, int Tasks, double? AvgFiles, double? AvgLines, double? AvgRounds, int? FileLimit, bool Underestimated);

public sealed record MatrixCellDto(string PlannedSize, string ActualSize, int Tasks);

public sealed record TrendDto(string Week, string Model, int Tasks, double? AvgScore);

public sealed record RepoDto(string Repo, int Tasks, double? PassRate, double? AvgScore);

public sealed record ExplorationDto(string Size, string Model, int Tasks, double? AvgScore);

public sealed record InsightsDto(
    OverviewDto Overview, List<ModelRowDto> Models, List<HeatCellDto> ByWork, List<HeatCellDto> ByTag,
    List<ReviewerDto> Reviewers, List<CalibrationDto> Calibration, List<MatrixCellDto> SizeMatrix,
    List<TrendDto> Trends, List<RepoDto> Repos, List<ExplorationDto> Exploration);

public static class InsightsBuilder
{
    private static readonly string[] Sizes = ["S", "M", "L", "XL"];

    public static InsightsDto Build(IReadOnlyList<ScoreRecord> records, RouterSettings settings, DateOnly today)
    {
        double? Weighted(IEnumerable<ScoreRecord> group) => WeightedScore(group, settings.HalfLifeDays, today);

        return new InsightsDto(
            BuildOverview(records, Weighted),
            records.GroupBy(r => (r.Size, r.Model))
                .OrderBy(g => Array.IndexOf(Sizes, g.Key.Size)).ThenBy(g => g.Key.Model)
                .Select(g => BuildModelRow(g.Key.Size, g.Key.Model, g.ToList(), Weighted))
                .ToList(),
            records.Where(r => !string.IsNullOrEmpty(r.Work))
                .GroupBy(r => (r.Model, Key: r.Work!))
                .Select(g => new HeatCellDto(g.Key.Model, g.Key.Key, g.Count(), Weighted(g)))
                .ToList(),
            records.SelectMany(r => (r.Tags ?? []).Select(tag => (Record: r, Tag: tag)))
                .GroupBy(x => (x.Record.Model, x.Tag))
                .Select(g => new HeatCellDto(g.Key.Model, g.Key.Tag, g.Count(), Weighted(g.Select(x => x.Record))))
                .ToList(),
            BuildReviewers(records),
            BuildCalibration(records, settings),
            records.Where(r => r.PlannedSize is not null && r.FilesChanged is not null)
                .GroupBy(r => (Planned: r.PlannedSize!, Actual: ActualSize(r.FilesChanged!.Value, settings)))
                .Select(g => new MatrixCellDto(g.Key.Planned, g.Key.Actual, g.Count()))
                .ToList(),
            records.GroupBy(r => (Week: IsoWeek(r.Date), r.Model))
                .OrderBy(g => g.Key.Week).ThenBy(g => g.Key.Model)
                .Select(g => new TrendDto(g.Key.Week, g.Key.Model, g.Count(), g.Average(r => r.Score)))
                .ToList(),
            records.Where(r => r.Repo is not null)
                .GroupBy(r => r.Repo!)
                .OrderByDescending(g => g.Count())
                .Select(g => new RepoDto(g.Key, g.Count(), Rate(g, r => r.Passed), g.Average(r => r.Score)))
                .ToList(),
            records.Where(r => r.HasRouteKind("exploring"))
                .GroupBy(r => (r.Size, r.Model))
                .Select(g => new ExplorationDto(g.Key.Size, g.Key.Model, g.Count(), g.Average(r => r.Score)))
                .ToList());
    }

    private static OverviewDto BuildOverview(IReadOnlyList<ScoreRecord> records, Func<IEnumerable<ScoreRecord>, double?> weighted)
    {
        var routed = records.Where(r => r.RouteKind is not null).ToList();
        var offloaded = records.Where(r => !r.IsClaude).ToList();
        return new OverviewDto(
            records.Count,
            Rate(records, r => r.Passed),
            Rate(records, r => r.Passed && r.Rounds == 0),
            weighted(records),
            records.Sum(r => r.Tokens ?? 0),
            records.Sum(r => r.DurationS ?? 0) / 60,
            ClaudeTokensSaved(records, offloaded),
            offloaded.Count,
            Rate(routed, r => r.HasRouteKind("fallback")),
            Rate(routed, r => r.HasRouteKind("escalated")),
            records.Count(r => r.HasRouteKind("exploring")),
            records.GroupBy(r => r.Model).Select(g => new CountDto(g.Key, g.Count()))
                .OrderByDescending(c => c.Count).ToList());
    }

    /// <summary>Estimate: each offloaded task would have cost the average Claude tokens of its size
    /// (its own token count when no Claude task of that size has run yet).</summary>
    private static double ClaudeTokensSaved(IReadOnlyList<ScoreRecord> records, IEnumerable<ScoreRecord> offloaded)
    {
        var claudeAverageBySize = records.Where(r => r.IsClaude && r.Tokens is not null)
            .GroupBy(r => r.Size)
            .ToDictionary(g => g.Key, g => g.Average(r => r.Tokens!.Value));
        return offloaded.Sum(r => claudeAverageBySize.TryGetValue(r.Size, out var avg) ? avg : r.Tokens ?? 0);
    }

    private static ModelRowDto BuildModelRow(string size, string model, List<ScoreRecord> group,
        Func<IEnumerable<ScoreRecord>, double?> weighted)
    {
        var lines = group.Sum(r => r.LinesChanged ?? 0);
        var withScope = group.Where(r => r.ScopeViolations is not null).ToList();
        var leadTimes = group.Where(r => r.RoutedAt is not null && r.VerdictAt is not null)
            .Select(r => (r.VerdictAt!.Value - r.RoutedAt!.Value).TotalMinutes).ToList();
        return new ModelRowDto(
            size, model, group.Count, weighted(group),
            Rate(group, r => r.Passed && r.Rounds == 0),
            lines > 0 ? group.Where(r => r.LinesChanged is not null).Sum(r => r.Bugs) * 100.0 / lines : null,
            Rate(withScope, r => r.ScopeViolations > 0),
            Average(group.Select(r => r.DurationS / 60)),
            Average(group.Select(r => r.Tokens)),
            leadTimes.Count > 0 ? leadTimes.Average() : null);
    }

    private static List<ReviewerDto> BuildReviewers(IEnumerable<ScoreRecord> records) => records
        .Where(r => r.Reviewer is not null)
        .GroupBy(r => r.Reviewer!)
        .Select(g =>
        {
            var confirmed = g.Sum(r => r.Bugs);
            var rejected = g.Sum(r => r.Rejected ?? 0);
            return new ReviewerDto(
                g.Key, g.Count(), g.Sum(r => r.FirstPassFindings ?? 0), confirmed, rejected,
                confirmed + rejected > 0 ? (double)confirmed / (confirmed + rejected) : null,
                Average(g.Select(r => (double?)r.ChecklistNotMet)));
        })
        .ToList();

    private static List<CalibrationDto> BuildCalibration(IEnumerable<ScoreRecord> records, RouterSettings settings) => records
        .Where(r => r.PlannedSize is not null && r.FilesChanged is not null)
        .GroupBy(r => r.PlannedSize!)
        .OrderBy(g => Array.IndexOf(Sizes, g.Key))
        .Select(g =>
        {
            var avgFiles = g.Average(r => r.FilesChanged!.Value);
            int? limit = settings.SizeFileLimits.TryGetValue(g.Key, out var l) ? l : null;
            return new CalibrationDto(g.Key, g.Count(), avgFiles, Average(g.Select(r => (double?)r.LinesChanged)),
                g.Average(r => r.Rounds), limit, limit is not null && avgFiles > limit);
        })
        .ToList();

    private static string ActualSize(int files, RouterSettings settings) =>
        Sizes.FirstOrDefault(s => settings.SizeFileLimits.TryGetValue(s, out var limit) && files <= limit) ?? Sizes[^1];

    private static double? WeightedScore(IEnumerable<ScoreRecord> records, double halfLifeDays, DateOnly today)
    {
        double total = 0, weights = 0;
        foreach (var r in records)
        {
            var weight = Math.Pow(0.5, (today.DayNumber - r.Date.DayNumber) / halfLifeDays);
            total += weight * r.Score;
            weights += weight;
        }
        return weights > 0 ? total / weights : null;
    }

    private static double? Rate<T>(IEnumerable<T> items, Func<T, bool> predicate)
    {
        var list = items as IReadOnlyCollection<T> ?? items.ToList();
        return list.Count > 0 ? (double)list.Count(predicate) / list.Count : null;
    }

    private static double? Average(IEnumerable<double?> values)
    {
        var present = values.OfType<double>().ToList();
        return present.Count > 0 ? present.Average() : null;
    }

    private static string IsoWeek(DateOnly date)
    {
        var day = date.ToDateTime(TimeOnly.MinValue);
        return $"{ISOWeek.GetYear(day)}-W{ISOWeek.GetWeekOfYear(day):D2}";
    }
}
