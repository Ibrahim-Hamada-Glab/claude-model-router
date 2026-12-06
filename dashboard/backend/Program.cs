using ModelRouter.Dashboard.Api;

var builder = WebApplication.CreateBuilder(args);
builder.Services.Configure<DataOptions>(builder.Configuration.GetSection(DataOptions.Section));
builder.Services.AddSingleton<ScoreStore>();

var app = builder.Build();

app.MapGet("/health", () => Results.Ok("ok"));

app.MapGet("/api/filters", async (ScoreStore store, CancellationToken ct) =>
{
    var records = await store.LoadScoresAsync(ct);
    return new FiltersDto(
        Repos: records.Select(r => r.Repo).OfType<string>().Distinct().Order().ToList(),
        Models: records.Select(r => r.Model).Distinct().Order().ToList(),
        From: records.Select(r => r.Date).DefaultIfEmpty().Min(),
        To: records.Select(r => r.Date).DefaultIfEmpty().Max());
});

app.MapGet("/api/insights", async ([AsParameters] InsightsQuery query, ScoreStore store, CancellationToken ct) =>
{
    var records = await store.LoadScoresAsync(ct);
    var settings = await store.LoadSettingsAsync(ct);
    return InsightsBuilder.Build(query.Apply(records), settings, DateOnly.FromDateTime(DateTime.Today));
});

app.Run();
