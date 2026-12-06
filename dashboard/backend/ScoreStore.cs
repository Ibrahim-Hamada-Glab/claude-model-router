using System.Text.Json;
using System.Text.Json.Serialization;
using Microsoft.Extensions.Options;

namespace ModelRouter.Dashboard.Api;

public sealed class DataOptions
{
    public const string Section = "Data";
    public string ScoresPath { get; set; } = "/data/scores.jsonl";
    public string RoutingPath { get; set; } = "/data/routing.json";
}

/// <summary>One line of the router's scores.jsonl (fields added in later plugin versions are nullable).</summary>
public sealed record ScoreRecord(
    DateOnly Date, string Plan, string Size, string? PlannedSize, string Model, string? Cli, string? Work,
    List<string>? Tags, string Result, int Rounds, int Bugs, double Score, int? FilesChanged, int? LinesChanged,
    double? DurationS, double? Tokens, string? Repo, string? RouteKind, DateTime? RoutedAt, DateTime? VerdictAt,
    string? Reviewer, int? FirstPassFindings, int? Rejected, int? ScopeViolations, int? ChecklistNotMet)
{
    public bool Passed => Result == "pass";
    public bool IsClaude => Model.StartsWith("claude", StringComparison.OrdinalIgnoreCase);
    public bool HasRouteKind(string kind) => RouteKind?.Split('+').Contains(kind) == true;
}

public sealed record RouterSettings(double HalfLifeDays, IReadOnlyDictionary<string, int> SizeFileLimits)
{
    public static readonly RouterSettings Default =
        new(60, new Dictionary<string, int> { ["S"] = 2, ["M"] = 5, ["L"] = 12 });
}

public sealed class ScoreStore(IOptions<DataOptions> options, ILogger<ScoreStore> logger)
{
    private static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        PropertyNameCaseInsensitive = true,
        NumberHandling = JsonNumberHandling.AllowReadingFromString,
    };

    public async Task<IReadOnlyList<ScoreRecord>> LoadScoresAsync(CancellationToken ct)
    {
        var path = options.Value.ScoresPath;
        if (!File.Exists(path))
        {
            logger.LogWarning("Scores file {Path} not found; returning no records", path);
            return [];
        }

        var records = new List<ScoreRecord>();
        var lineNumber = 0;
        await foreach (var line in File.ReadLinesAsync(path, ct))
        {
            lineNumber++;
            if (string.IsNullOrWhiteSpace(line))
            {
                continue;
            }
            try
            {
                if (JsonSerializer.Deserialize<ScoreRecord>(line, Json) is { } record)
                {
                    records.Add(record);
                }
            }
            catch (JsonException ex)
            {
                logger.LogWarning(ex, "Skipping invalid line {Line} in {Path}", lineNumber, path);
            }
        }
        return records;
    }

    public async Task<RouterSettings> LoadSettingsAsync(CancellationToken ct)
    {
        var path = options.Value.RoutingPath;
        if (!File.Exists(path))
        {
            return RouterSettings.Default;
        }

        await using var stream = File.OpenRead(path);
        using var doc = await JsonDocument.ParseAsync(stream, cancellationToken: ct);
        var root = doc.RootElement;
        var halfLife = root.TryGetProperty("scoring", out var scoring) && scoring.TryGetProperty("halfLifeDays", out var h)
            ? h.GetDouble()
            : RouterSettings.Default.HalfLifeDays;
        var limits = root.TryGetProperty("sizeFileLimits", out var l)
            ? l.EnumerateObject().ToDictionary(p => p.Name, p => p.Value.GetInt32())
            : RouterSettings.Default.SizeFileLimits;
        return new RouterSettings(halfLife, limits);
    }
}
