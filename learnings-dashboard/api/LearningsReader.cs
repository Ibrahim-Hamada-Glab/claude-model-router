using System.Text.Json;
using Microsoft.Extensions.Options;

namespace LearningsDashboard.Api;

/// <summary>Reads every top-level repo's .learnings/learnings.jsonl under the configured root.</summary>
public sealed class LearningsReader(IOptions<LearningsOptions> options, ILogger<LearningsReader> logger)
{
    private const string LearningsDir = ".learnings";
    private const string LearningsFile = "learnings.jsonl";
    private const string RecallLogFile = "recall-log.jsonl";
    private const string HitLogFile = "hits.jsonl";
    private const string FailureOutcome = "failure";

    private static readonly JsonSerializerOptions Json = new() { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };

    public async Task<Dashboard> ReadAsync(CancellationToken ct)
    {
        var root = options.Value.Root;
        if (!Directory.Exists(root))
            throw new DirectoryNotFoundException($"Learnings root not found: '{root}'. Set Learnings:Root.");

        var records = new List<RepoLearning>();
        var recalls = new List<(string Repo, RecallLogEntry Entry)>();
        var hits = new List<(string Repo, HitLogEntry Entry)>();
        var badLines = new List<string>();
        foreach (var dir in Directory.EnumerateDirectories(root))
        {
            var repo = Path.GetFileName(dir);
            var learnings = Path.Combine(dir, LearningsDir);
            await ReadJsonLinesAsync<LearningRecord>(repo, Path.Combine(learnings, LearningsFile), r => records.Add(new RepoLearning(repo, r)), badLines, ct);
            await ReadJsonLinesAsync<RecallLogEntry>(repo, Path.Combine(learnings, RecallLogFile), e => recalls.Add((repo, e)), badLines, ct);
            await ReadJsonLinesAsync<HitLogEntry>(repo, Path.Combine(learnings, HitLogFile), e => hits.Add((repo, e)), badLines, ct);
        }

        var live = RemoveSuperseded(records);
        return new Dashboard(
            DateTime.Now,
            live.OrderByDescending(r => r.Record.Ts).ToList(),
            BuildStats(live),
            BuildUsage(live, recalls, hits),
            BuildRepoUsage(recalls, hits),
            badLines);
    }

    private async Task ReadJsonLinesAsync<T>(string repo, string file, Action<T> add, List<string> badLines, CancellationToken ct)
    {
        if (!File.Exists(file))
            return;
        var label = $"{repo}/{Path.GetFileName(file)}";
        var lineNumber = 0;
        await foreach (var line in File.ReadLinesAsync(file, ct))
        {
            lineNumber++;
            if (string.IsNullOrWhiteSpace(line))
                continue;
            try
            {
                add(JsonSerializer.Deserialize<T>(line, Json) ?? throw new JsonException("Line is null."));
            }
            catch (JsonException ex)
            {
                logger.LogWarning(ex, "Skipping malformed line at {File}:{Line}", label, lineNumber);
                badLines.Add($"{label}:{lineNumber}");
            }
        }
    }

    /// <summary>Counts recalls and hits per live record; borrowed ids ("from" set) count for the owning repo.</summary>
    private static List<RecordUsage> BuildUsage(
        List<RepoLearning> live,
        List<(string Repo, RecallLogEntry Entry)> recalls,
        List<(string Repo, HitLogEntry Entry)> hits)
    {
        var recalled = recalls
            .SelectMany(r => r.Entry.Ids.Select(i => (Repo: i.From ?? r.Repo, i.Id)))
            .CountBy(k => k)
            .ToDictionary();
        var used = hits
            .GroupBy(h => (Repo: h.Entry.From ?? h.Repo, h.Entry.Id))
            .ToDictionary(g => g.Key, g => (Count: g.Count(), LastNote: g.MaxBy(h => h.Entry.Ts).Entry.Note));

        return live
            .Select(r =>
            {
                var key = (r.Repo, r.Record.Id);
                var recalledCount = recalled.GetValueOrDefault(key);
                var hit = used.GetValueOrDefault(key);
                return new RecordUsage(r.Repo, r.Record.Id, recalledCount, hit.Count, hit.LastNote,
                    hit.Count == 0 && recalledCount >= StatsRules.PruneMinRecalls);
            })
            .ToList();
    }

    private static List<RepoUsage> BuildRepoUsage(
        List<(string Repo, RecallLogEntry Entry)> recalls,
        List<(string Repo, HitLogEntry Entry)> hits)
    {
        var recallCounts = recalls.CountBy(r => r.Repo).ToDictionary();
        var hitCounts = hits.CountBy(h => h.Repo).ToDictionary();
        return recallCounts.Keys.Union(hitCounts.Keys)
            .Order()
            .Select(repo => new RepoUsage(repo, recallCounts.GetValueOrDefault(repo), hitCounts.GetValueOrDefault(repo)))
            .ToList();
    }

    private static List<RepoLearning> RemoveSuperseded(List<RepoLearning> records)
    {
        var superseded = records
            .Where(r => r.Record.SupersedesId is not null)
            .Select(r => (r.Repo, r.Record.SupersedesId))
            .ToHashSet();
        return records.Where(r => !superseded.Contains((r.Repo, r.Record.Id))).ToList();
    }

    private static List<TypeStat> BuildStats(List<RepoLearning> records) =>
        records
            .GroupBy(r => (r.Repo, r.Record.TaskType))
            .Select(g =>
            {
                var recent = g.OrderByDescending(r => r.Record.Ts).Take(StatsRules.RecentWindow).ToList();
                var failureRate = recent.Count(r => r.Record.Outcome == FailureOutcome) / (double)recent.Count;
                var tooFew = recent.Count < StatsRules.MinSample;
                return new TypeStat(g.Key.Repo, g.Key.TaskType, g.Count(), recent.Count, failureRate,
                    tooFew, !tooFew && failureRate > StatsRules.FailureAlertRatio);
            })
            .OrderBy(s => s.Repo).ThenBy(s => s.TaskType)
            .ToList();
}
