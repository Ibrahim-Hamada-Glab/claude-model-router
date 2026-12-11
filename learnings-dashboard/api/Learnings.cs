namespace LearningsDashboard.Api;

public sealed class LearningsOptions
{
    public string Root { get; set; } = "";
}

/// <summary>Thresholds mirror ~/.claude/hooks/learn.py (STATS_RECENT, STATS_MIN_SAMPLE, FAILURE_ALERT_RATIO); keep them in sync.</summary>
public static class StatsRules
{
    public const int RecentWindow = 10;
    public const int MinSample = 5;
    public const double FailureAlertRatio = 0.4;
    /// <summary>Mirrors learn.py PRUNE_MIN_RECALLS: recalled this often and never used means prune candidate.</summary>
    public const int PruneMinRecalls = 3;
}

public sealed record LearningRecord(
    string Id,
    DateTime Ts,
    string TaskType,
    string Summary,
    string Approach,
    string Outcome,
    string WhatWorked,
    string WhatFailed,
    double Confidence,
    string[] Tags,
    string? SupersedesId,
    bool HumanConfirmed);

public sealed record RepoLearning(string Repo, LearningRecord Record);

public sealed record TypeStat(
    string Repo,
    string TaskType,
    int Total,
    int Recent,
    double RecentFailureRate,
    bool TooFew,
    bool Flagged);

public sealed record RecalledId(string Id, string? From);

public sealed record RecallLogEntry(DateTime Ts, string? Type, string[] Tags, RecalledId[] Ids);

public sealed record HitLogEntry(DateTime Ts, string Id, string? From, string? Note);

/// <summary>Usage of one record; Repo is the repo that owns the record, not the one that recalled it.</summary>
public sealed record RecordUsage(string Repo, string Id, int Recalled, int Used, string? LastNote, bool PruneCandidate);

public sealed record RepoUsage(string Repo, int Recalls, int Hits);

public sealed record Dashboard(
    DateTime GeneratedAt,
    IReadOnlyList<RepoLearning> Records,
    IReadOnlyList<TypeStat> Stats,
    IReadOnlyList<RecordUsage> Usage,
    IReadOnlyList<RepoUsage> RepoUsage,
    IReadOnlyList<string> BadLines);
