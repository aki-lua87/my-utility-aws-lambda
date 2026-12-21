"""AWS の標準 CloudWatch メトリクスから利用状況を集計する。

コスト方針:
- GetMetricData は使わず GetMetricStatistics / ListMetrics（無料枠 100 万リクエスト/月の対象）のみ使用
- ListMetrics で「直近2週間にデータがあるメトリクス」を先に把握し、存在しないメトリクスは問い合わせない
- 詳細メトリクス（API Gateway のメソッド別など）は有効化しない・参照しない
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from functools import partial
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
from usage_model import (
    JST,
    ErrorKind,
    Exclusions,
    FetchError,
    Metric,
    ReportWindow,
    Resource,
    ServiceReport,
    error_rate,
    max_metric,
    ratio_metric,
    sum_metric,
)

logger = logging.getLogger(__name__)

# boto3 標準リトライ（指数バックオフ付き、上限あり）
BOTO_CONFIG = Config(retries={"max_attempts": 5, "mode": "standard"}, connect_timeout=5, read_timeout=20)
HOURLY = 3600
MAX_WORKERS = 4

PERMISSION_CODES = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnrecognizedClientException", "NotAuthorized"}
THROTTLE_CODES = {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded", "LimitExceededException"}

Dims = dict[str, str]
ClientFactory = Callable[[str, str], Any]


def default_client_factory(service: str, region: str) -> Any:
    return boto3.client(service, region_name=region, config=BOTO_CONFIG)


def classify_aws_error(exc: Exception, action: str) -> FetchError:
    if isinstance(exc, FetchError):
        return exc
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code in PERMISSION_CODES:
            return FetchError(ErrorKind.PERMISSION, f"{action} ({code})")
        if code in THROTTLE_CODES:
            return FetchError(ErrorKind.RATE_LIMIT, f"{action} ({code})")
        return FetchError(ErrorKind.API, f"{action} ({code or 'ClientError'})")
    if isinstance(exc, ReadTimeoutError | ConnectTimeoutError):
        return FetchError(ErrorKind.TIMEOUT, action)
    if isinstance(exc, EndpointConnectionError):
        return FetchError(ErrorKind.API, f"{action} (接続失敗)")
    if isinstance(exc, BotoCoreError):
        return FetchError(ErrorKind.API, f"{action} ({type(exc).__name__})")
    return FetchError(ErrorKind.UNKNOWN, f"{action} ({type(exc).__name__})")


# ---------------------------------------------------------------------------
# CloudWatch アクセス
# ---------------------------------------------------------------------------


class MetricCatalog:
    """ListMetrics の結果（直近2週間にデータのあるメトリクスとディメンションの組）。"""

    def __init__(self, cloudwatch: Any, namespace: str) -> None:
        self._sets: dict[str, list[Dims]] = defaultdict(list)
        try:
            for page in cloudwatch.get_paginator("list_metrics").paginate(Namespace=namespace):
                for metric in page.get("Metrics", []):
                    dims = {d["Name"]: d["Value"] for d in metric.get("Dimensions", [])}
                    self._sets[metric["MetricName"]].append(dims)
        except Exception as exc:
            raise classify_aws_error(exc, f"cloudwatch:ListMetrics {namespace}") from exc

    def has(self, metric: str, dims: Dims) -> bool:
        return dims in self._sets.get(metric, [])

    def variants(self, metric: str, base: Dims, optional: Iterable[str] = ()) -> list[Dims]:
        """base と完全一致する組があればそれのみ。無ければ base + optional のみで構成される組を返す。"""
        if self.has(metric, base):
            return [base]
        allowed = set(base) | set(optional)
        return [d for d in self._sets.get(metric, []) if set(d) <= allowed and set(d) > set(base) and all(d.get(k) == v for k, v in base.items())]

    def with_dimension(self, metric: str, base: Dims, extra: str) -> list[Dims]:
        """base + extra の1ディメンションのみで構成される組（DynamoDB の Operation 別など）。"""
        keys = set(base) | {extra}
        return [d for d in self._sets.get(metric, []) if set(d) == keys and all(d.get(k) == v for k, v in base.items())]


class CloudWatchReader:
    def __init__(self, cloudwatch: Any, window: ReportWindow) -> None:
        self.cw = cloudwatch
        self.window = window

    @staticmethod
    def _dims(dims: Dims) -> list[dict[str, str]]:
        return [{"Name": k, "Value": v} for k, v in dims.items()]

    def daily(self, namespace: str, metric: str, dims: Dims, statistics: list[str]) -> dict[str, dict[date, float]]:
        """1時間粒度で8日分を1回で取得し、JST の日ごとに集計する（Sum/SampleCount は合計、Maximum は最大）。

        1時間単位のバケット開始時刻は JST 日境界（UTC 15:00）と一致するため日付の割当は厳密。
        """
        try:
            resp = self.cw.get_metric_statistics(
                Namespace=namespace,
                MetricName=metric,
                Dimensions=self._dims(dims),
                StartTime=self.window.start_utc(self.window.days[0]),
                EndTime=self.window.end_utc(self.window.target),
                Period=HOURLY,
                Statistics=statistics,
            )
        except Exception as exc:
            raise classify_aws_error(exc, f"cloudwatch:GetMetricStatistics {namespace}/{metric}") from exc
        valid_days = set(self.window.days)
        result: dict[str, dict[date, float]] = {s: {} for s in statistics}
        for dp in resp.get("Datapoints", []):
            day = dp["Timestamp"].astimezone(JST).date()
            if day not in valid_days:
                continue
            for stat in statistics:
                if stat not in dp:
                    continue
                bucket = result[stat]
                if stat in ("Maximum",):
                    bucket[day] = max(bucket.get(day, dp[stat]), dp[stat])
                elif stat == "Minimum":
                    bucket[day] = min(bucket.get(day, dp[stat]), dp[stat])
                else:
                    bucket[day] = bucket.get(day, 0.0) + dp[stat]
        return result

    def percentile(self, namespace: str, metric: str, dims: Dims, start: datetime, end: datetime, stat: str = "p95") -> float | None:
        """期間全体を1バケットとしてパーセンタイルを取得する（日別値の平均は取らない）。"""
        try:
            resp = self.cw.get_metric_statistics(
                Namespace=namespace,
                MetricName=metric,
                Dimensions=self._dims(dims),
                StartTime=start,
                EndTime=end,
                Period=int((end - start).total_seconds()),
                ExtendedStatistics=[stat],
            )
        except Exception as exc:
            raise classify_aws_error(exc, f"cloudwatch:GetMetricStatistics {namespace}/{metric} {stat}") from exc
        points = [dp for dp in resp.get("Datapoints", []) if stat in dp.get("ExtendedStatistics", {})]
        if len(points) != 1:
            return None
        return float(points[0]["ExtendedStatistics"][stat])

    # -- 複数ディメンション組の合算 -----------------------------------------

    def summed(self, namespace: str, metric: str, variants: list[Dims], statistics: list[str]) -> dict[str, dict[date, float]]:
        """加算可能な統計（Sum / SampleCount）を複数ディメンション組で合算する。"""
        total: dict[str, dict[date, float]] = {s: {} for s in statistics}
        for dims in variants:
            part = self.daily(namespace, metric, dims, statistics)
            for stat, series in part.items():
                for day, value in series.items():
                    total[stat][day] = total[stat].get(day, 0.0) + value
        return total


def _run_parallel(tasks: list[Callable[[], Resource]]) -> list[Resource]:
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        return list(pool.map(lambda task: task(), tasks))


def _safe_resource(name: str, build: Callable[[], Resource]) -> Callable[[], Resource]:
    def run() -> Resource:
        try:
            return build()
        except Exception as exc:
            error = classify_aws_error(exc, name)
            logger.warning("resource fetch failed: %s %s", name, error.kind.name)
            return Resource(name=name, error=error)

    return run


# ---------------------------------------------------------------------------
# Lambda
# ---------------------------------------------------------------------------


def collect_lambda(region: str, window: ReportWindow, exclusions: Exclusions, factory: ClientFactory) -> ServiceReport:
    report = ServiceReport("AWS", "Lambda", "lambda", region)
    try:
        client = factory("lambda", region)
        names = [fn["FunctionName"] for page in client.get_paginator("list_functions").paginate() for fn in page.get("Functions", [])]
        cw = factory("cloudwatch", region)
        catalog = MetricCatalog(cw, "AWS/Lambda")
    except Exception as exc:
        report.error = classify_aws_error(exc, "lambda:ListFunctions")
        return report

    reader = CloudWatchReader(cw, window)
    targets = sorted(n for n in names if not exclusions.excluded("lambda", n))
    excluded = len(names) - len(targets)
    if excluded:
        report.notes.append(f"除外: {excluded}件")

    def build(name: str) -> Resource:
        dims = {"FunctionName": name}

        def sums(metric: str) -> dict[date, float]:
            return reader.daily("AWS/Lambda", metric, dims, ["Sum"])["Sum"] if catalog.has(metric, dims) else {}

        invocations = sum_metric("実行回数", sums("Invocations"), window)
        errors = sum_metric("エラー数", sums("Errors"), window, alert=True)
        errors.extra = error_rate(errors.value, invocations.value)
        throttles = sum_metric("スロットリング", sums("Throttles"), window, alert=True)
        if catalog.has("Duration", dims):
            d = reader.daily("AWS/Lambda", "Duration", dims, ["Sum", "SampleCount"])
            duration = ratio_metric("平均実行時間", d["Sum"], d["SampleCount"], window, unit="ms")
        else:
            duration = Metric("平均実行時間", None, unit="ms")
        if catalog.has("ConcurrentExecutions", dims):
            c = reader.daily("AWS/Lambda", "ConcurrentExecutions", dims, ["Maximum"])["Maximum"]
            concurrency = max_metric("最大同時実行数", c, window)
        else:
            concurrency = Metric("最大同時実行数", None, note="関数別メトリクスなし")
        return Resource(name, [invocations, errors, throttles, duration, concurrency], activity=invocations.value)

    report.resources = _run_parallel([_safe_resource(n, partial(build, n)) for n in targets])

    try:
        if catalog.has("ConcurrentExecutions", {}):
            account = reader.daily("AWS/Lambda", "ConcurrentExecutions", {}, ["Maximum"])["Maximum"]
            report.summary.append(max_metric("アカウント最大同時実行数", account, window))
    except FetchError as exc:
        report.notes.append(f"アカウント同時実行数取得失敗 ({exc.describe()})")
    return report


# ---------------------------------------------------------------------------
# API Gateway (REST / HTTP)
# ---------------------------------------------------------------------------


def _api_resource(
    name: str,
    base: Dims,
    metric_names: dict[str, str],
    catalog: MetricCatalog,
    reader: CloudWatchReader,
    window: ReportWindow,
) -> Resource:
    """REST / HTTP 共通の API 集計。metric_names は論理名→CloudWatch メトリクス名。

    API 単位（ApiName / ApiId のみ）の組が無い場合はステージ単位の組を合算する。
    """
    ns = "AWS/ApiGateway"

    def sums(key: str) -> dict[date, float]:
        metric = metric_names[key]
        return reader.summed(ns, metric, catalog.variants(metric, base, ["Stage"]), ["Sum"])["Sum"]

    count = sum_metric("リクエスト数", sums("count"), window)
    err4 = sum_metric("4xxエラー", sums("4xx"), window, alert=True)
    err4.extra = error_rate(err4.value, count.value)
    err5 = sum_metric("5xxエラー", sums("5xx"), window, alert=True)
    err5.extra = error_rate(err5.value, count.value)

    latency_name = metric_names["latency"]
    variants = catalog.variants(latency_name, base, ["Stage"])
    lat = reader.summed(ns, latency_name, variants, ["Sum", "SampleCount"])
    avg = ratio_metric("平均応答時間", lat["Sum"], lat["SampleCount"], window, unit="ms")
    notes: list[str] = []
    if len(variants) == 1:
        dims = variants[0]
        p95 = Metric(
            "P95応答時間",
            reader.percentile(ns, latency_name, dims, window.start_utc(window.target), window.end_utc(window.target)),
            reader.percentile(ns, latency_name, dims, window.start_utc(window.previous), window.end_utc(window.previous)),
            reader.percentile(ns, latency_name, dims, window.start_utc(window.baseline_days[0]), window.end_utc(window.baseline_days[-1])),
            unit="ms",
            baseline_label="直近7日間P95比",
        )
    else:
        p95 = Metric("P95応答時間", None, unit="ms")
        if len(variants) > 1:
            notes.append("複数ステージのためP95は算出不可（ステージ間で合成しない）")
    return Resource(name, [count, err4, err5, avg, p95], activity=count.value, notes=notes)


def collect_rest_apis(region: str, window: ReportWindow, exclusions: Exclusions, factory: ClientFactory) -> ServiceReport:
    report = ServiceReport("AWS", "API Gateway (REST)", "apigateway", region)
    try:
        client = factory("apigateway", region)
        apis = [api for page in client.get_paginator("get_rest_apis").paginate() for api in page.get("items", [])]
        cw = factory("cloudwatch", region)
        catalog = MetricCatalog(cw, "AWS/ApiGateway") if apis else None
    except Exception as exc:
        report.error = classify_aws_error(exc, "apigateway:GET /restapis")
        return report
    if catalog is None:
        return report

    reader = CloudWatchReader(cw, window)
    names: dict[str, list[str]] = defaultdict(list)
    for api in apis:
        if not exclusions.excluded("apigateway", api["name"], api["id"]):
            names[api["name"]].append(api["id"])
    names_rest = {"count": "Count", "4xx": "4XXError", "5xx": "5XXError", "latency": "Latency"}

    def build(name: str, ids: list[str]) -> Resource:
        # REST API の標準メトリクスは ApiName ディメンション（非ASCII文字は除去される）
        resource = _api_resource(name, {"ApiName": name}, names_rest, catalog, reader, window)
        if len(ids) > 1:
            resource.notes.append(f"同名API {len(ids)}件のメトリクスは区別されません")
        return resource

    report.resources = _run_parallel([_safe_resource(n, partial(build, n, i)) for n, i in sorted(names.items())])
    return report


def _get_http_apis(client: Any) -> list[dict[str, Any]]:
    apis: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(100):
        resp = client.get_apis(**({"NextToken": token} if token else {}))
        apis.extend(resp.get("Items", []))
        token = resp.get("NextToken")
        if not token:
            break
    return apis


def collect_http_apis(region: str, window: ReportWindow, exclusions: Exclusions, factory: ClientFactory) -> ServiceReport:
    report = ServiceReport("AWS", "API Gateway (HTTP)", "apigateway", region)
    try:
        client = factory("apigatewayv2", region)
        all_apis = _get_http_apis(client)
        cw = factory("cloudwatch", region)
        apis = [a for a in all_apis if a.get("ProtocolType") == "HTTP"]
        catalog = MetricCatalog(cw, "AWS/ApiGateway") if apis else None
    except Exception as exc:
        report.error = classify_aws_error(exc, "apigateway:GET /apis")
        return report
    websocket = len(all_apis) - len(apis)
    if websocket:
        report.notes.append(f"WebSocket API {websocket}件は対象外（メトリクス体系が異なるため）")
    if catalog is None:
        return report

    reader = CloudWatchReader(cw, window)
    # HTTP API は ApiId ディメンションでメトリクス名も小文字の 4xx / 5xx
    names_http = {"count": "Count", "4xx": "4xx", "5xx": "5xx", "latency": "Latency"}
    targets = [a for a in apis if not exclusions.excluded("apigateway", a["Name"], a["ApiId"])]
    labels = {a["ApiId"]: f"{a['Name']} ({a['ApiId']})" for a in targets}
    report.resources = _run_parallel(
        [_safe_resource(labels[a["ApiId"]], partial(_api_resource, labels[a["ApiId"]], {"ApiId": a["ApiId"]}, names_http, catalog, reader, window)) for a in sorted(targets, key=lambda a: a["Name"])]
    )
    return report


# ---------------------------------------------------------------------------
# DynamoDB
# ---------------------------------------------------------------------------


def collect_dynamodb(region: str, window: ReportWindow, exclusions: Exclusions, factory: ClientFactory) -> ServiceReport:
    report = ServiceReport("AWS", "DynamoDB", "dynamodb", region)
    try:
        client = factory("dynamodb", region)
        tables = [t for page in client.get_paginator("list_tables").paginate() for t in page.get("TableNames", [])]
        cw = factory("cloudwatch", region)
        catalog = MetricCatalog(cw, "AWS/DynamoDB") if tables else None
    except Exception as exc:
        report.error = classify_aws_error(exc, "dynamodb:ListTables")
        return report
    if catalog is None:
        return report

    reader = CloudWatchReader(cw, window)
    ns = "AWS/DynamoDB"
    report.notes.append("消費容量はキャパシティユニット（RCU/WCU）でありリクエスト件数ではありません")

    def build(table: str) -> Resource:
        base = {"TableName": table}

        def sums(metric: str) -> dict[date, float]:
            # テーブル全体（GSI 別・Source 別ではない）の組のみ
            return reader.daily(ns, metric, base, ["Sum"])["Sum"] if catalog.has(metric, base) else {}

        rcu = sum_metric("読み取り消費容量", sums("ConsumedReadCapacityUnits"), window, unit="cu")
        wcu = sum_metric("書き込み消費容量", sums("ConsumedWriteCapacityUnits"), window, unit="cu")
        read_thr = sum_metric("読み取りスロットリングイベント", sums("ReadThrottleEvents"), window, alert=True)
        write_thr = sum_metric("書き込みスロットリングイベント", sums("WriteThrottleEvents"), window, alert=True)
        throttled = reader.summed(ns, "ThrottledRequests", catalog.with_dimension("ThrottledRequests", base, "Operation"), ["Sum"])["Sum"]
        throttled_req = sum_metric("スロットリングされたリクエスト", throttled, window, alert=True)
        # SuccessfulRequestLatency は Operation 別にのみ発行される。件数で重み付けして平均を合成する。
        lat = reader.summed(ns, "SuccessfulRequestLatency", catalog.with_dimension("SuccessfulRequestLatency", base, "Operation"), ["Sum", "SampleCount"])
        latency = ratio_metric("平均応答時間(成功リクエスト)", lat["Sum"], lat["SampleCount"], window, unit="ms")
        activity = (rcu.value or 0.0) + (wcu.value or 0.0) + lat["SampleCount"].get(window.target, 0.0)
        return Resource(table, [rcu, wcu, read_thr, write_thr, throttled_req, latency], activity=activity)

    targets = sorted(t for t in tables if not exclusions.excluded("dynamodb", t))
    report.resources = _run_parallel([_safe_resource(t, partial(build, t)) for t in targets])
    return report


# ---------------------------------------------------------------------------


COLLECTORS = (collect_rest_apis, collect_http_apis, collect_lambda, collect_dynamodb)


def collect_all(regions: list[str], window: ReportWindow, exclusions: Exclusions, factory: ClientFactory = default_client_factory) -> list[ServiceReport]:
    reports: list[ServiceReport] = []
    for region in regions:
        for collector in COLLECTORS:
            try:
                reports.append(collector(region, window, exclusions, factory))
            except Exception as exc:  # 想定外の例外でも他サービスの集計は継続
                logger.exception("collector failed: %s %s", collector.__name__, region)
                name = collector.__name__.removeprefix("collect_")
                reports.append(ServiceReport("AWS", name, name, region, error=classify_aws_error(exc, collector.__name__)))
    return reports
