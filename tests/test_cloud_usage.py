"""Tests for the daily cloud usage report (no live AWS / Cloudflare / Discord calls)."""

import importlib.util
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

SOURCE = Path(__file__).resolve().parents[1] / "src" / "batch" / "cloud-usage"
sys.path.insert(0, str(SOURCE))

import aws_metrics  # noqa: E402
import cloudflare_metrics  # noqa: E402
import discord_report  # noqa: E402
from usage_model import JST, ErrorKind, Exclusions, FetchError, Metric, ReportWindow, Resource, ServiceReport, ratio_metric, sum_metric  # noqa: E402

_spec = importlib.util.spec_from_file_location("cloud_usage_app", SOURCE / "app.py")
app = importlib.util.module_from_spec(_spec)
sys.modules["cloud_usage_app"] = app
_spec.loader.exec_module(app)

WINDOW = ReportWindow(date(2026, 12, 20))


# ---------------------------------------------------------------------------
# 集計期間・計算
# ---------------------------------------------------------------------------


def test_window_uses_previous_jst_day():
    window = ReportWindow.for_run(datetime(2026, 12, 21, 3, 0, tzinfo=UTC))  # 12:00 JST
    assert window.target == date(2026, 12, 20)
    assert window.previous == date(2026, 12, 19)
    assert window.start_utc(window.target) == datetime(2026, 12, 19, 15, 0, tzinfo=UTC)
    assert window.end_utc(window.target) == datetime(2026, 12, 20, 15, 0, tzinfo=UTC)
    assert window.baseline_days[0] == date(2026, 12, 13) and window.baseline_days[-1] == date(2026, 12, 19)
    assert len(window.days) == 8


def test_sum_metric_treats_missing_days_as_zero_and_avoids_zero_division():
    metric = sum_metric("req", {WINDOW.target: 10.0}, WINDOW)
    assert (metric.value, metric.prev, metric.baseline) == (10.0, 0.0, 0.0)
    line = discord_report.metric_line(metric)
    assert "↑(比較元0)" in line
    assert "±0" in discord_report.metric_line(sum_metric("req", {}, WINDOW))


def test_change_rate_format():
    assert discord_report.fmt_change(120, 100, "前日比") == "前日比 +20.0%"
    assert discord_report.fmt_change(None, 100, "前日比") == "前日比 —"


def test_ratio_metric_weights_by_count_instead_of_averaging_daily_averages():
    days = WINDOW.baseline_days
    sums = {days[0]: 1000.0, days[1]: 10.0}
    counts = {days[0]: 100.0, days[1]: 1.0}
    metric = ratio_metric("lat", sums, counts, WINDOW)
    assert metric.value is None  # 対象日は件数0 → データなし（0ではない）
    assert metric.baseline == pytest.approx(1010 / 101)


def test_exclusions():
    ex = Exclusions("lambda:test-*, shared-name ,d1:abcd", self_function="monitor")
    assert ex.excluded("lambda", "monitor")
    assert ex.excluded("lambda", "test-fn")
    assert not ex.excluded("dynamodb", "test-fn")
    assert ex.excluded("workers", "shared-name")
    assert ex.excluded("d1", "mydb", "abcd")


# ---------------------------------------------------------------------------
# AWS
# ---------------------------------------------------------------------------


def _paginator(pages):
    paginator = MagicMock()
    paginator.paginate.return_value = pages
    return paginator


def _hourly(day: date, values: dict[str, float]) -> list[dict]:
    """JST の日の中の1時間バケット（2件）を返す。"""
    start = ReportWindow.start_utc(day)
    return [{"Timestamp": start + timedelta(hours=h), **values} for h in (0, 23)]


class FakeCloudWatch:
    def __init__(self, metrics: list[tuple[str, dict]], data: dict[str, list[dict]], percentiles: float | None = None):
        self.metrics = metrics
        self.data = data
        self.percentiles = percentiles
        self.calls: list[dict] = []

    def get_paginator(self, name):
        assert name == "list_metrics"
        return _paginator([{"Metrics": [{"MetricName": m, "Dimensions": [{"Name": k, "Value": v} for k, v in d.items()]} for m, d in self.metrics]}])

    def get_metric_statistics(self, **kwargs):
        self.calls.append(kwargs)
        assert not ("Statistics" in kwargs and "ExtendedStatistics" in kwargs)
        if "ExtendedStatistics" in kwargs:
            stat = kwargs["ExtendedStatistics"][0]
            return {"Datapoints": [] if self.percentiles is None else [{"Timestamp": kwargs["StartTime"], "ExtendedStatistics": {stat: self.percentiles}}]}
        return {"Datapoints": self.data.get(kwargs["MetricName"], [])}


def _factory(clients: dict):
    return lambda service, region: clients[service]


def test_cloudwatch_reader_buckets_hours_into_jst_days():
    cw = FakeCloudWatch([], {"Invocations": _hourly(WINDOW.target, {"Sum": 5.0}) + _hourly(WINDOW.previous, {"Sum": 1.0})})
    result = aws_metrics.CloudWatchReader(cw, WINDOW).daily("AWS/Lambda", "Invocations", {"FunctionName": "f"}, ["Sum"])
    assert result["Sum"] == {WINDOW.target: 10.0, WINDOW.previous: 2.0}
    call = cw.calls[0]
    assert call["Period"] == 3600
    assert call["StartTime"] == ReportWindow.start_utc(WINDOW.baseline_days[0])
    assert call["EndTime"] == ReportWindow.end_utc(WINDOW.target)


def test_collect_lambda_excludes_self_and_skips_absent_metrics():
    lam = MagicMock()
    lam.get_paginator.return_value = _paginator([{"Functions": [{"FunctionName": "busy"}, {"FunctionName": "idle"}, {"FunctionName": "monitor"}]}])
    busy = {"FunctionName": "busy"}
    cw = FakeCloudWatch(
        [("Invocations", busy), ("Errors", busy), ("Duration", busy)],
        {
            "Invocations": _hourly(WINDOW.target, {"Sum": 50.0}),
            "Errors": _hourly(WINDOW.target, {"Sum": 1.0}),
            "Duration": _hourly(WINDOW.target, {"Sum": 1000.0, "SampleCount": 50.0}),
        },
    )
    report = aws_metrics.collect_lambda("ap-northeast-1", WINDOW, Exclusions("", "monitor"), _factory({"lambda": lam, "cloudwatch": cw}))
    assert [r.name for r in report.resources] == ["busy", "idle"]
    busy_r, idle_r = report.resources
    metrics = {m.label: m for m in busy_r.metrics}
    assert metrics["実行回数"].value == 100.0
    assert metrics["エラー数"].alerting and "エラー率 2.00%" in metrics["エラー数"].extra
    assert metrics["平均実行時間"].value == pytest.approx(20.0)
    assert metrics["最大同時実行数"].value is None  # 関数別メトリクスなし（0 とは区別）
    assert idle_r.activity == 0 and idle_r.inactive
    queried = {c["MetricName"] for c in cw.calls if c["Dimensions"] == [{"Name": "FunctionName", "Value": "idle"}]}
    assert queried == set()  # ListMetrics に存在しないメトリクスは問い合わせない


def test_http_api_uses_api_id_and_lowercase_metric_names():
    v2 = MagicMock()
    v2.get_apis.return_value = {"Items": [{"Name": "web", "ApiId": "abc123", "ProtocolType": "HTTP"}, {"Name": "ws", "ApiId": "ws1", "ProtocolType": "WEBSOCKET"}]}
    dims = {"ApiId": "abc123"}
    cw = FakeCloudWatch(
        [("Count", dims), ("4xx", dims), ("5xx", dims), ("Latency", dims)],
        {"Count": _hourly(WINDOW.target, {"Sum": 10.0}), "5xx": _hourly(WINDOW.target, {"Sum": 1.0}), "Latency": _hourly(WINDOW.target, {"Sum": 200.0, "SampleCount": 10.0})},
        percentiles=42.0,
    )
    report = aws_metrics.collect_http_apis("ap-northeast-1", WINDOW, Exclusions(), _factory({"apigatewayv2": v2, "cloudwatch": cw}))
    assert any("WebSocket" in n for n in report.notes)
    metrics = {m.label: m for m in report.resources[0].metrics}
    assert metrics["リクエスト数"].value == 20.0
    assert metrics["5xxエラー"].value == 2.0
    assert metrics["P95応答時間"].value == 42.0
    names = {c["MetricName"] for c in cw.calls}
    assert "4XXError" not in names and "5xx" in names
    p95_periods = sorted(c["Period"] for c in cw.calls if "ExtendedStatistics" in c)
    assert p95_periods == [86400, 86400, 7 * 86400]  # 日別と7日間を個別に算出（平均しない）


def test_rest_api_uses_api_name_dimension():
    gw = MagicMock()
    gw.get_paginator.return_value = _paginator([{"items": [{"name": "rest", "id": "r1"}]}])
    dims = {"ApiName": "rest"}
    cw = FakeCloudWatch([("Count", dims), ("4XXError", dims)], {"Count": _hourly(WINDOW.target, {"Sum": 3.0}), "4XXError": _hourly(WINDOW.target, {"Sum": 1.0})})
    report = aws_metrics.collect_rest_apis("ap-northeast-1", WINDOW, Exclusions(), _factory({"apigateway": gw, "cloudwatch": cw}))
    metrics = {m.label: m for m in report.resources[0].metrics}
    assert metrics["4xxエラー"].value == 2.0
    assert {c["MetricName"] for c in cw.calls} == {"Count", "4XXError"}


def test_dynamodb_reports_capacity_units_not_requests():
    ddb = MagicMock()
    ddb.get_paginator.return_value = _paginator([{"TableNames": ["t"]}])
    base = {"TableName": "t"}
    cw = FakeCloudWatch(
        [("ConsumedReadCapacityUnits", base), ("SuccessfulRequestLatency", {"TableName": "t", "Operation": "GetItem"}), ("SuccessfulRequestLatency", {"TableName": "t", "Operation": "Query"})],
        {"ConsumedReadCapacityUnits": _hourly(WINDOW.target, {"Sum": 1.5}), "SuccessfulRequestLatency": _hourly(WINDOW.target, {"Sum": 10.0, "SampleCount": 4.0})},
    )
    report = aws_metrics.collect_dynamodb("ap-northeast-1", WINDOW, Exclusions(), _factory({"dynamodb": ddb, "cloudwatch": cw}))
    metrics = {m.label: m for m in report.resources[0].metrics}
    assert metrics["読み取り消費容量"].value == 3.0 and metrics["読み取り消費容量"].unit == "cu"
    assert metrics["平均応答時間(成功リクエスト)"].value == pytest.approx(2.5)
    assert any("リクエスト件数ではありません" in n for n in report.notes)


def test_aws_permission_error_is_isolated_per_service():
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListFunctions")
    lam = MagicMock()
    lam.get_paginator.return_value.paginate.side_effect = denied
    ddb = MagicMock()
    ddb.get_paginator.return_value = _paginator([{"TableNames": []}])
    gw = MagicMock()
    gw.get_paginator.return_value = _paginator([{"items": []}])
    v2 = MagicMock()
    v2.get_apis.return_value = {"Items": []}
    cw = FakeCloudWatch([], {})
    reports = aws_metrics.collect_all(["ap-northeast-1"], WINDOW, Exclusions(), _factory({"lambda": lam, "dynamodb": ddb, "apigateway": gw, "apigatewayv2": v2, "cloudwatch": cw}))
    by_key = {r.service: r for r in reports}
    assert by_key["Lambda"].error.kind == ErrorKind.PERMISSION
    assert by_key["DynamoDB"].error is None


def test_throttling_classified_as_rate_limit():
    err = ClientError({"Error": {"Code": "Throttling", "Message": "slow down"}}, "GetMetricStatistics")
    assert aws_metrics.classify_aws_error(err, "x").kind == ErrorKind.RATE_LIMIT


# ---------------------------------------------------------------------------
# Cloudflare
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status: int, body: dict | None = None, headers: dict | None = None):
        self.status_code = status
        self._body = body or {}
        self.headers = headers or {}

    def json(self):
        return self._body


class FakeCloudflareSession:
    def __init__(self, handler):
        self.headers: dict = {}
        self.handler = handler
        self.calls: list[tuple] = []

    def request(self, method, url, timeout=None, params=None, json=None):
        self.calls.append((method, url, params, json))
        return self.handler(method, url, params, json)


def _gql_rows(query: str, prefix: str, rows_for_day) -> dict:
    data = {}
    for day in WINDOW.days:
        alias = f"{prefix}{day.strftime('%Y%m%d')}"
        if alias in query:
            data[alias] = rows_for_day(day)
    return data


def _cloudflare_handler(method, url, params, body):
    if url.endswith("/workers/scripts"):
        return FakeResponse(200, {"success": True, "result": [{"id": "api-worker"}, {"id": "idle-worker"}]})
    if url.endswith("/pages/projects"):
        return FakeResponse(
            200,
            {
                "success": True,
                "result": [
                    {"name": "blog", "subdomain": "blog.pages.dev", "domains": ["blog.pages.dev", "blog.example.com"], "production_script_name": "pages-worker--1-production", "uses_functions": True},
                    {"name": "static", "subdomain": "static.pages.dev", "domains": ["static.pages.dev"], "uses_functions": False},
                ],
                "result_info": {"page": 1, "total_pages": 1},
            },
        )
    if url.endswith("/rum/site_info/list"):
        return FakeResponse(200, {"success": True, "result": [{"site_tag": "tag1", "rules": [{"host": "blog.example.com"}]}], "result_info": {"total_pages": 1}})
    if url.endswith("/d1/database"):
        return FakeResponse(200, {"success": True, "result": [{"uuid": "db-1", "name": "main", "file_size": 2048}], "result_info": {"total_pages": 1}})
    if url.endswith("/graphql"):
        query = body["query"]
        if "quantiles" in query:
            data = {}
            for day in (WINDOW.previous, WINDOW.target):
                data[f"q{day.strftime('%Y%m%d')}"] = [{"quantiles": {"cpuTimeP50": 1500, "cpuTimeP99": 9000}, "dimensions": {"scriptName": "api-worker"}}]
        elif "sampleInterval" in query:
            data = {"s": [{"avg": {"sampleInterval": 1}, "dimensions": {"scriptName": "api-worker"}}]}
        elif "workersInvocationsAdaptive" in query:
            data = _gql_rows(
                query,
                "d",
                lambda day: [
                    {"sum": {"requests": 100 if day == WINDOW.target else 50, "errors": 2}, "dimensions": {"scriptName": "api-worker"}},
                ],
            )
        elif "rumPageloadEventsAdaptiveGroups" in query:
            data = {}
            for day in WINDOW.days:
                data[f"s0_{day.strftime('%Y%m%d')}"] = [{"count": 30, "sum": {"visits": 10}}]
        elif "d1AnalyticsAdaptiveGroups" in query:
            assert "datetimeHour_geq" in query
            data = _gql_rows(query, "d", lambda day: [{"sum": {"readQueries": 5, "writeQueries": 1, "rowsRead": 500, "rowsWritten": 3}, "dimensions": {"databaseId": "db-1"}}])
        elif "pagesFunctionsInvocationsAdaptiveGroups" in query:
            data = _gql_rows(query, "p", lambda day: [{"sum": {"requests": 7, "errors": 0}, "dimensions": {"scriptName": "pages-worker--1-production"}}])
        else:
            raise AssertionError(query)
        return FakeResponse(200, {"data": {"viewer": {"accounts": [data]}}, "errors": None})
    raise AssertionError(url)


def test_cloudflare_collect_all():
    session = FakeCloudflareSession(_cloudflare_handler)
    client = cloudflare_metrics.CloudflareClient("secret-token", "acc", session=session, sleep=lambda s: None)
    result = cloudflare_metrics.collect_all(None, None, WINDOW, Exclusions(), {"db-1": 1024.0}, client=client)
    services = {s.service: s for s in result.reports}

    workers = services["Workers"]
    assert workers.error is None
    api = {m.label: m for m in workers.resources[0].metrics}
    assert api["リクエスト数"].value == 100 and api["リクエスト数"].prev == 50
    assert not api["リクエスト数"].approx  # sampleInterval == 1 を確認済み
    assert api["CPU時間 P50"].value == 1.5 and api["CPU時間 P50"].baseline_label is None
    idle = workers.resources[1]
    assert idle.name == "idle-worker" and idle.inactive
    assert idle.metrics[0].approx  # サンプリング状況不明 → 推定値扱い

    pages = {r.name: r for r in services["Pages"].resources}
    blog = {m.label: m for m in pages["blog"].metrics}
    assert blog["PV(Web Analytics)"].value == 30 and blog["PV(Web Analytics)"].approx
    assert blog["Functions リクエスト数"].value == 7
    assert any("Web Analytics未設定" in n for n in pages["static"].notes)
    assert pages["static"].activity is None and not pages["static"].inactive

    d1 = {m.label: m for m in services["D1"].resources[0].metrics}
    assert d1["読み取り行数"].value == 500 and d1["読み取り行数"].approx
    assert d1["容量(取得時点)"].value == 2048 and d1["容量(取得時点)"].prev == 1024
    assert result.d1_sizes == {"db-1": 2048.0}

    # 対象日は JST 境界で区切られている
    worker_query = next(c[3]["query"] for c in session.calls if c[3] and "sum { requests errors }" in c[3]["query"])
    assert '"2026-12-19T15:00:00Z"' in worker_query and '"2026-12-20T14:59:59Z"' in worker_query


def test_cloudflare_missing_config():
    result = cloudflare_metrics.collect_all(None, "acc", WINDOW, Exclusions(), {})
    assert result.reports[0].error.kind == ErrorKind.CONFIG
    assert "CLOUDFLARE_API_TOKEN" in result.reports[0].error.message


def test_cloudflare_permission_and_rate_limit_classification():
    session = FakeCloudflareSession(lambda *a: FakeResponse(403, {"success": False}))
    client = cloudflare_metrics.CloudflareClient("secret-token", "acc", session=session, sleep=lambda s: None)
    with pytest.raises(FetchError) as exc:
        client.rest_get("/x", "REST x")
    assert exc.value.kind == ErrorKind.PERMISSION
    assert "secret-token" not in exc.value.describe()

    session = FakeCloudflareSession(lambda *a: FakeResponse(429, {}, {"Retry-After": "1"}))
    client = cloudflare_metrics.CloudflareClient("secret-token", "acc", session=session, sleep=lambda s: None)
    with pytest.raises(FetchError) as exc:
        client.rest_get("/x", "REST x")
    assert exc.value.kind == ErrorKind.RATE_LIMIT
    assert len(session.calls) == cloudflare_metrics.MAX_ATTEMPTS

    gql = FakeCloudflareSession(lambda *a: FakeResponse(200, {"data": None, "errors": [{"message": "not authorized for that account"}]}))
    client = cloudflare_metrics.CloudflareClient("t", "acc", session=gql, sleep=lambda s: None)
    with pytest.raises(FetchError) as exc:
        client.graphql("query {}", "GraphQL")
    assert exc.value.kind == ErrorKind.PERMISSION


def test_cloudflare_partial_failure_keeps_other_services():
    def handler(method, url, params, body):
        if url.endswith("/graphql") and "workersInvocationsAdaptive" in body["query"]:
            return FakeResponse(200, {"errors": [{"message": "internal error"}]})
        return _cloudflare_handler(method, url, params, body)

    client = cloudflare_metrics.CloudflareClient("t", "acc", session=FakeCloudflareSession(handler), sleep=lambda s: None)
    result = cloudflare_metrics.collect_all(None, None, WINDOW, Exclusions(), {}, client=client)
    services = {s.service: s for s in result.reports}
    assert services["Workers"].error.kind == ErrorKind.API
    assert services["D1"].error is None and services["D1"].resources


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------


def _many_services(n: int) -> list[ServiceReport]:
    resources = [
        Resource(f"function-with-a-fairly-long-name-{i:04d}", [sum_metric(f"指標{j}", {WINDOW.target: i * 10.0, WINDOW.previous: 5.0}, WINDOW) for j in range(6)], activity=float(i)) for i in range(n)
    ]
    return [ServiceReport("AWS", "Lambda", "lambda", "ap-northeast-1", resources=resources)]


def test_discord_messages_respect_limits():
    report = discord_report.Report(WINDOW, _many_services(120))
    payloads = discord_report.build_messages(report, max_messages=50)
    assert len(payloads) > 1
    for payload in payloads:
        assert len(payload["embeds"]) <= 10
        assert sum(discord_report.embed_length(e) for e in payload["embeds"]) <= 6000
        for embed in payload["embeds"]:
            assert len(embed["title"]) <= 256
            assert len(embed.get("description", "")) <= 4096
            assert len(embed["fields"]) <= 25
            for field in embed["fields"]:
                assert len(field["name"]) <= 256 and 0 < len(field["value"]) <= 1024
        assert payload["allowed_mentions"] == {"parse": []}


def test_discord_message_cap_adds_notice():
    payloads = discord_report.build_messages(discord_report.Report(WINDOW, _many_services(300)), max_messages=2)
    assert len(payloads) == 2
    assert payloads[-1]["embeds"][-1]["title"].startswith("⚠️ 通知量の上限")
    assert sum(discord_report.embed_length(e) for e in payloads[-1]["embeds"]) <= 6000


def test_discord_hide_inactive_and_failures_listed():
    services = [
        ServiceReport(
            "AWS",
            "Lambda",
            "lambda",
            "ap-northeast-1",
            resources=[
                Resource("active", [Metric("実行回数", 3.0, 1.0, 2.0)], activity=3.0),
                Resource("idle", [Metric("実行回数", 0.0, 0.0, 0.0)], activity=0.0),
                Resource("broken", error=FetchError(ErrorKind.TIMEOUT, "GetMetricStatistics")),
            ],
        ),
        ServiceReport("Cloudflare", "Workers", "workers", error=FetchError(ErrorKind.PERMISSION, "REST workers/scripts (HTTP 403)")),
    ]
    payloads = discord_report.build_messages(discord_report.Report(WINDOW, services, hide_inactive=True))
    text = json.dumps(payloads, ensure_ascii=False)
    assert "アクセスのないリソース 1件を省略" in text
    assert '"name": "idle"' not in text
    assert "タイムアウト: GetMetricStatistics" in text
    assert "権限不足: REST workers/scripts (HTTP 403)" in text
    assert "2026-12-20" in text


def test_post_messages_raises_without_leaking_url():
    session = MagicMock()
    session.post.return_value = FakeResponse(404)
    url = "https://discord.com/api/webhooks/secret/value"
    with pytest.raises(discord_report.NotificationError) as exc:
        discord_report.post_messages(url, [{"embeds": []}], session=session, sleep=lambda s: None)
    assert "secret" not in str(exc.value)


def test_post_messages_retries_rate_limit():
    session = MagicMock()
    session.post.side_effect = [FakeResponse(429, {"retry_after": 0.1}), FakeResponse(204)]
    waits: list[float] = []
    discord_report.post_messages("https://example.invalid", [{"embeds": []}], session=session, sleep=waits.append)
    assert waits == [0.1]


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.delenv("CONFIG_PARAMETER", raising=False)
    monkeypatch.delenv("TABLE_NAME", raising=False)
    monkeypatch.setenv("AWS_REGIONS", "ap-northeast-1,us-east-1")
    monkeypatch.setenv("HIDE_INACTIVE_RESOURCES", "true")


def _fake_cf(*args, **kwargs):
    return cloudflare_metrics.CloudflareResult([ServiceReport("Cloudflare", "Workers", "workers")], {})


def test_handler_dry_run(env):
    with (
        patch.object(app.cloudflare_metrics, "collect_all", side_effect=_fake_cf),
        patch.object(app.aws_metrics, "collect_all", return_value=[ServiceReport("AWS", "Lambda", "lambda", "ap-northeast-1")]) as aws,
        patch.object(app.discord_report, "post_messages") as post,
    ):
        result = app.lambda_handler({"dry_run": True, "date": "2026-12-20"}, None)
    body = json.loads(result["body"])
    assert body["target"] == "2026-12-20" and body["payloads"]
    assert aws.call_args.args[0] == ["ap-northeast-1", "us-east-1"]
    post.assert_not_called()


def test_handler_notification_failure_fails_invocation(env):
    with (
        patch.object(app.cloudflare_metrics, "collect_all", side_effect=_fake_cf),
        patch.object(app.aws_metrics, "collect_all", return_value=[]),
        patch.object(app.discord_report, "post_messages", side_effect=discord_report.NotificationError("Discord通知失敗")),
        pytest.raises(discord_report.NotificationError),
    ):
        app.lambda_handler({}, None)


def test_handler_without_webhook_fails(monkeypatch):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("CONFIG_PARAMETER", raising=False)
    with pytest.raises(app.ConfigError):
        app.lambda_handler({}, None)


def test_handler_state_skip_and_inventory_diff(env, monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "aki-utils-test")
    store = MagicMock()
    store.load.return_value = {"last_reported_date": "2026-12-19", "inventory": {"aws:lambda:ap-northeast-1": ["old", "kept"]}}
    lam = ServiceReport("AWS", "Lambda", "lambda", "ap-northeast-1", resources=[Resource("kept"), Resource("new")])
    with (
        patch.object(app, "StateStore", return_value=store),
        patch.object(app.cloudflare_metrics, "collect_all", side_effect=_fake_cf),
        patch.object(app.aws_metrics, "collect_all", return_value=[lam]),
        patch.object(app.discord_report, "post_messages") as post,
    ):
        app.lambda_handler({"date": "2026-12-20"}, None)
        text = json.dumps(post.call_args.args[1], ensure_ascii=False)
        assert "🆕 aws:lambda:ap-northeast-1: new" in text
        assert "🗑️ aws:lambda:ap-northeast-1: old" in text
        saved = store.save.call_args.args[0]
        assert saved["last_reported_date"] == "2026-12-20"

        store.load.return_value = saved
        post.reset_mock()
        result = app.lambda_handler({"date": "2026-12-20"}, None)
        assert json.loads(result["body"])["skipped"] is True
        post.assert_not_called()


def test_jst_constant():
    assert datetime(2026, 1, 1, tzinfo=JST).utcoffset() == timedelta(hours=9)


def test_alerts_only_in_summary_section():
    lam = ServiceReport(
        "AWS",
        "Lambda",
        "lambda",
        "ap-northeast-1",
        resources=[
            Resource(
                "fn",
                [
                    Metric("実行回数", 5.0, 1.0, 1.0),
                    Metric("エラー数", 2.0, 0.0, 0.0, alert=True, extra="エラー率 40.00%"),
                    Metric("スロットリング", 0.0, 0.0, 0.0, alert=True),
                    Metric("平均実行時間", None, unit="ms"),  # データなしは省略しない
                ],
                activity=5.0,
            )
        ],
        summary=[Metric("実行回数(合計)", 5.0, 1.0, 1.0), Metric("エラー数(合計)", 2.0, 0.0, 0.0, alert=True)],
    )
    lines = discord_report.resource_lines(lam.resources[0])
    assert not any("エラー" in line or "スロットリング" in line for line in lines)
    assert any("データなし" in line for line in lines)

    summary, service = discord_report.build_messages(discord_report.Report(WINDOW, [lam]))[0]["embeds"]
    alerts = next(f for f in summary["fields"] if f["name"].startswith("⚠️"))
    assert alerts["value"] == "Lambda (ap-northeast-1) / fn: エラー数 2 (エラー率 40.00%)"
    assert "エラー" not in json.dumps(service, ensure_ascii=False)


def test_no_totals_only_per_resource_values():
    client = cloudflare_metrics.CloudflareClient("t", "acc", session=FakeCloudflareSession(_cloudflare_handler), sleep=lambda s: None)
    result = cloudflare_metrics.collect_all(None, None, WINDOW, Exclusions(), {}, client=client)
    for service in result.reports:
        assert service.summary == []
    payloads = discord_report.build_messages(discord_report.Report(WINDOW, result.reports))
    text = json.dumps(payloads, ensure_ascii=False)
    assert "合計" not in text
    assert "**D1**: 対象 1件" in text
    assert "読み取り行数: **≈500**" in text  # リソース別の値と前日比は残る


# ---------------------------------------------------------------------------
# Lambda 詳細の非表示 / 月次棚卸
# ---------------------------------------------------------------------------

import monthly_report  # noqa: E402


def _lambda_service():
    return ServiceReport(
        "AWS",
        "Lambda",
        "lambda",
        "ap-northeast-1",
        resources=[
            Resource("busy", [Metric("実行回数", 5.0, 1.0, 1.0), Metric("エラー数", 1.0, 0.0, 0.0, alert=True)], activity=5.0),
            Resource("idle", [Metric("実行回数", 0.0, 0.0, 0.0)], activity=0.0),
        ],
    )


def test_lambda_details_hidden_but_alerts_kept():
    report = discord_report.Report(WINDOW, [_lambda_service()], hidden_details={"lambda"})
    payloads = discord_report.build_messages(report)
    titles = [e["title"] for p in payloads for e in p["embeds"]]
    assert not any("Lambda" in t for t in titles[1:])
    text = json.dumps(payloads, ensure_ascii=False)
    assert "対象 2件（詳細は非表示）" in text
    assert "busy: エラー数 1" in text  # エラーはサマリー欄に出る

    shown = discord_report.build_messages(discord_report.Report(WINDOW, [_lambda_service()]))
    assert any("AWS / Lambda" in e["title"] for p in shown for e in p["embeds"])


def test_monthly_accumulate_and_report():
    services = [_lambda_service(), ServiceReport("Cloudflare", "Pages", "pages", resources=[Resource("no-measure", activity=None)])]
    acts = monthly_report.daily_activity(services)
    acc = monthly_report.accumulate(None, date(2026, 12, 30), acts)
    acc = monthly_report.accumulate(acc, date(2026, 12, 31), acts)
    acc = monthly_report.accumulate(acc, date(2026, 12, 31), acts)  # 同日の再実行は二重計上しない
    assert acc["days"] == ["2026-12-30", "2026-12-31"]
    assert acc["activity"]["AWS|Lambda (ap-northeast-1)|busy"] == 10.0
    assert monthly_report.is_month_end(date(2026, 12, 31)) and not monthly_report.is_month_end(date(2026, 12, 30))

    # 月が変わると累積はリセット
    assert monthly_report.accumulate(acc, date(2027, 1, 1), acts)["days"] == ["2027-01-01"]

    current = set(acts) - {"AWS|Lambda (ap-northeast-1)|idle"}
    text = json.dumps(monthly_report.build_messages(acc, current), ensure_ascii=False)
    assert "2026年12月" in text and "集計日数: 2/31日" in text
    assert "一度もアクセスのなかったリソース: 1件" in text
    assert "idle（削除済み）" in text
    assert "busy" not in text
    assert "アクセスを計測できなかったリソース" in text and "no-measure" in text


def test_handler_sends_monthly_on_month_end(env, monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "aki-utils-test")
    store = MagicMock()
    store.load.return_value = {"last_reported_date": "2026-12-30", "inventory": {}}
    with (
        patch.object(app, "StateStore", return_value=store),
        patch.object(app.cloudflare_metrics, "collect_all", side_effect=_fake_cf),
        patch.object(app.aws_metrics, "collect_all", return_value=[_lambda_service()]),
        patch.object(app.discord_report, "post_messages") as post,
    ):
        body = json.loads(app.lambda_handler({"date": "2026-12-31"}, None)["body"])
        assert body["monthly_messages"] == 1
        assert post.call_count == 2  # 日次 → 月次
        assert "月次棚卸レポート" in json.dumps(post.call_args_list[1].args[1], ensure_ascii=False)
        assert store.save.call_args.args[0]["last_monthly_report"] == "2026-12"

        # 月末以外では月次を送らない
        post.reset_mock()
        store.load.return_value = {}
        body = json.loads(app.lambda_handler({"date": "2026-12-29"}, None)["body"])
        assert body["monthly_messages"] == 0 and post.call_count == 1
