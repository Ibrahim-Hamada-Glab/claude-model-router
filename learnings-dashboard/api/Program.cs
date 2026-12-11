using LearningsDashboard.Api;

var builder = WebApplication.CreateBuilder(args);
builder.Services.Configure<LearningsOptions>(builder.Configuration.GetSection("Learnings"));
builder.Services.AddSingleton<LearningsReader>();

var app = builder.Build();
app.UseDefaultFiles();
app.UseStaticFiles();
app.MapGet("/api/learnings", (LearningsReader reader, CancellationToken ct) => reader.ReadAsync(ct));
app.MapFallbackToFile("index.html");
app.Run();
