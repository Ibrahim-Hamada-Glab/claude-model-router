FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY ModelRouter.Dashboard.Api.csproj .
RUN dotnet restore
COPY . .
RUN dotnet publish -c Release -o /app --no-restore

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /app .
ENV ASPNETCORE_HTTP_PORTS=8080 \
    Data__ScoresPath=/data/scores.jsonl \
    Data__RoutingPath=/data/routing.json
EXPOSE 8080
USER $APP_UID
ENTRYPOINT ["dotnet", "ModelRouter.Dashboard.Api.dll"]
