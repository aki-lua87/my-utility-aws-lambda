"""Cloudflare（Workers / Pages / D1）の利用状況を GraphQL Analytics API と REST API から集計する。

- 名前に "Adaptive" を含むデータセットは適応サンプリング対象のため、推定値（≈）として扱う
- 1日ごとに alias を並べて1リクエストで取得する（JST の日境界で正確に区切るため・
  データセットごとの最大問い合わせ期間制限に掛からないようにするため）
- パーセンタイル（CPU 時間）は日ごとに個別算出し、平均は取らない
- Pages の PV は Web Analytics（RUM）のみから取得し、HTTP リクエスト数とは混同しない
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import requests
from usage_model import (
    ErrorKind,
    Exclusions,
    FetchError,
    Metric,
    ReportWindow,
    Resource,
    ServiceReport,
    error_rate,
    sum_metric,
)

logger = logging.getLogger(__name__)

API_BASE = "https://api.cloudflare.com/client/v4"
MAX_ATTEMPTS = 3
BACKOFF_BASE = 1.0
MAX_RETRY_WAIT = 30.0
REQUEST_TIMEOUT = 20
MAX_PAGES = 100
SAFE_TAG = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _alias(prefix: str, day: date) -> str:
    return f"{prefix}{day.strftime('%Y%m%d')}"


class CloudflareClient:
    def __init__(self, token: str, account_id: str, session: requests.Session | None = None, sleep: Callable[[float], None] = time.sleep) -> None:
        self.account_id = account_id
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self.sleep = sleep

    def _request(self, method: str, url: str, label: str, **kwargs: Any) -> requests.Response:
        """上限付きリトライ（429 / 5xx / タイムアウト / 接続エラー）。例外メッセージにトークンを含めない。"""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self.session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
            except requests.Timeout as exc:
                if attempt == MAX_ATTEMPTS:
                    raise FetchError(ErrorKind.TIMEOUT, label) from exc
            except requests.RequestException as exc:
                if attempt == MAX_ATTEMPTS:
                    raise FetchError(ErrorKind.API, f"{label} (接続失敗: {type(exc).__name__})") from exc
            else:
                if resp.status_code in (401, 403):
                    raise FetchError(ErrorKind.PERMISSION, f"{label} (HTTP {resp.status_code})")
                if resp.status_code == 429 or resp.status_code >= 500:
                    if attempt == MAX_ATTEMPTS:
                        kind = ErrorKind.RATE_LIMIT if resp.status_code == 429 else ErrorKind.API
                        raise FetchError(kind, f"{label} (HTTP {resp.status_code})")
                    retry_after = resp.headers.get("Retry-After")
                    wait = float(retry_after) if retry_after and retry_after.isdigit() else BACKOFF_BASE * 2 ** (attempt - 1)
                    self.sleep(min(wait, MAX_RETRY_WAIT))
                    continue
                return resp
            self.sleep(BACKOFF_BASE * 2 ** (attempt - 1))
        raise FetchError(ErrorKind.UNKNOWN, label)  # pragma: no cover

    @staticmethod
    def _api_errors(body: dict[str, Any]) -> str:
        errors = body.get("errors") or []
        return "; ".join(str(e.get("message", e))[:200] for e in errors if isinstance(e, dict))[:400]

    def rest_get(self, path: str, label: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = self._request("GET", f"{API_BASE}{path}", label, params=params)
        try:
            body = resp.json()
        except ValueError as exc:
            raise FetchError(ErrorKind.API, f"{label} (HTTP {resp.status_code}, 不正なレスポンス)") from exc
        if resp.status_code >= 400 or not body.get("success", False):
            raise FetchError(ErrorKind.API, f"{label} (HTTP {resp.status_code}: {self._api_errors(body)})")
        return body

    def rest_paginated(self, path: str, label: str, per_page: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            body = self.rest_get(path, label, {"page": page, "per_page": per_page})
            result = body.get("result") or []
            items.extend(result)
            info = body.get("result_info") or {}
            total_pages = info.get("total_pages")
            if total_pages is None and info.get("total_count") is not None and info.get("per_page"):
                total_pages = -(-int(info["total_count"]) // int(info["per_page"]))
            if not result or total_pages is None or page >= int(total_pages):
                break
        return items

    def graphql(self, query: str, label: str) -> dict[str, Any]:
        resp = self._request("POST", f"{API_BASE}/graphql", label, json={"query": query, "variables": {"accountTag": self.account_id}})
        try:
            body = resp.json()
        except ValueError as exc:
            raise FetchError(ErrorKind.API, f"{label} (HTTP {resp.status_code}, 不正なレスポンス)") from exc
        errors = body.get("errors")
        if errors:
            message = self._api_errors(body)
            lowered = message.lower()
            if "authz" in lowered or "not authorized" in lowered or "permission" in lowered or "unauthorized" in lowered:
                kind = ErrorKind.PERMISSION
            elif "rate limit" in lowered or "limit exceeded" in lowered or "too many" in lowered:
                kind = ErrorKind.RATE_LIMIT
            else:
                kind = ErrorKind.API
            raise FetchError(kind, f"{label} ({message})")
        accounts = ((body.get("data") or {}).get("viewer") or {}).get("accounts") or []
        if not accounts:
            raise FetchError(ErrorKind.PERMISSION, f"{label} (アカウントにアクセスできません)")
        return accounts[0]


def _account_query(nodes: list[str]) -> str:
    body = "\n".join(nodes)
    return f"query ($accountTag: string!) {{ viewer {{ accounts(filter: {{accountTag: $accountTag}}) {{\n{body}\n}} }} }}"


def _day_filter(window: ReportWindow, day: date, geq: str = "datetime_geq", leq: str = "datetime_leq", step: timedelta = timedelta(seconds=1)) -> str:
    start = window.start_utc(day)
    end = window.end_utc(day) - step
    return f'{geq}: "{_iso(start)}", {leq}: "{_iso(end)}"'


# ---------------------------------------------------------------------------
# Workers（Pages Functions の値もここから引く）
# ---------------------------------------------------------------------------


@dataclass
class WorkersData:
    requests: dict[str, dict[date, float]] = field(default_factory=dict)  # scriptName -> day -> requests
    errors: dict[str, dict[date, float]] = field(default_factory=dict)
    cpu: dict[str, dict[str, dict[date, float]]] = field(default_factory=dict)  # scriptName -> P50/P99 -> day
    cpu_error: FetchError | None = None
    exact_scripts: set[str] = field(default_factory=set)  # sampleInterval == 1 を確認できたスクリプト

    def approx(self, script: str) -> bool:
        return script not in self.exact_scripts


def fetch_workers_data(client: CloudflareClient, window: ReportWindow) -> WorkersData:
    data = WorkersData()
    nodes = [f"{_alias('d', day)}: workersInvocationsAdaptive(limit: 10000, filter: {{{_day_filter(window, day)}}}) {{ sum {{ requests errors }} dimensions {{ scriptName }} }}" for day in window.days]
    result = client.graphql(_account_query(nodes), "GraphQL workersInvocationsAdaptive")
    for day in window.days:
        for row in result.get(_alias("d", day)) or []:
            script = row["dimensions"]["scriptName"]
            data.requests.setdefault(script, {})[day] = data.requests.get(script, {}).get(day, 0.0) + float(row["sum"]["requests"] or 0)
            data.errors.setdefault(script, {})[day] = data.errors.get(script, {}).get(day, 0.0) + float(row["sum"]["errors"] or 0)

    # CPU 時間パーセンタイル（対象日・前日を個別に算出。異なる期間の値を平均しない）
    try:
        q_nodes = [
            f"{_alias('q', day)}: workersInvocationsAdaptive(limit: 10000, filter: {{{_day_filter(window, day)}}}) {{ quantiles {{ cpuTimeP50 cpuTimeP99 }} dimensions {{ scriptName }} }}"
            for day in (window.previous, window.target)
        ]
        q_result = client.graphql(_account_query(q_nodes), "GraphQL workers CPU時間")
        for day in (window.previous, window.target):
            for row in q_result.get(_alias("q", day)) or []:
                per_script = data.cpu.setdefault(row["dimensions"]["scriptName"], {"P50": {}, "P99": {}})
                per_script["P50"][day] = float(row["quantiles"]["cpuTimeP50"] or 0) / 1000  # μs -> ms
                per_script["P99"][day] = float(row["quantiles"]["cpuTimeP99"] or 0) / 1000
    except FetchError as exc:
        data.cpu_error = exc

    # サンプリング率（取得できなければ全て推定値扱い）
    try:
        s_node = f"s: workersInvocationsAdaptive(limit: 10000, filter: {{{_day_filter(window, window.target)}}}) {{ avg {{ sampleInterval }} dimensions {{ scriptName }} }}"
        s_result = client.graphql(_account_query([s_node]), "GraphQL workers sampleInterval")
        for row in s_result.get("s") or []:
            if float((row.get("avg") or {}).get("sampleInterval") or 0) == 1.0:
                data.exact_scripts.add(row["dimensions"]["scriptName"])
    except FetchError as exc:
        logger.info("sampleInterval unavailable: %s", exc.kind.name)
    return data


def fetch_pages_functions_data(client: CloudflareClient, window: ReportWindow) -> WorkersData:
    """Pages Functions の実行回数・エラー数（Workers とは別データセット）。scriptName はプロジェクトの production_script_name。"""
    data = WorkersData()
    nodes = [
        f"{_alias('p', day)}: pagesFunctionsInvocationsAdaptiveGroups(limit: 10000, filter: {{{_day_filter(window, day)}}}) {{ sum {{ requests errors }} dimensions {{ scriptName }} }}"
        for day in window.days
    ]
    result = client.graphql(_account_query(nodes), "GraphQL pagesFunctionsInvocationsAdaptiveGroups")
    for day in window.days:
        for row in result.get(_alias("p", day)) or []:
            script = row["dimensions"]["scriptName"]
            data.requests.setdefault(script, {})[day] = data.requests.get(script, {}).get(day, 0.0) + float(row["sum"]["requests"] or 0)
            data.errors.setdefault(script, {})[day] = data.errors.get(script, {}).get(day, 0.0) + float(row["sum"]["errors"] or 0)
    return data


def _invocation_metrics(data: WorkersData, script: str, window: ReportWindow, prefix: str = "") -> tuple[list[Metric], float]:
    approx = data.approx(script)
    req = sum_metric(f"{prefix}リクエスト数", data.requests.get(script, {}), window, approx=approx)
    err = sum_metric(f"{prefix}エラー数", data.errors.get(script, {}), window, approx=approx, alert=True)
    err.extra = error_rate(err.value, req.value)
    return [req, err], req.value or 0.0


def collect_workers(client: CloudflareClient, data: WorkersData | FetchError, window: ReportWindow, exclusions: Exclusions) -> ServiceReport:
    report = ServiceReport("Cloudflare", "Workers", "workers")
    try:
        scripts = [s["id"] for s in client.rest_get(f"/accounts/{client.account_id}/workers/scripts", "REST workers/scripts").get("result") or []]
    except FetchError as exc:
        report.error = exc
        return report
    if isinstance(data, FetchError):
        report.error = data
        return report

    for script in sorted(s for s in scripts if not exclusions.excluded("workers", s)):
        metrics, activity = _invocation_metrics(data, script, window)
        if script in data.cpu:
            for q in ("P50", "P99"):
                series = data.cpu[script][q]
                metrics.append(Metric(f"CPU時間 {q}", series.get(window.target), series.get(window.previous), unit="ms", approx=data.approx(script), baseline_label=None))
        elif data.cpu_error is None:
            metrics.append(Metric("CPU時間 P50/P99", None, unit="ms", baseline_label=None))
        report.resources.append(Resource(script, metrics, activity=activity))
    if data.cpu_error:
        report.notes.append(f"CPU時間取得失敗 ({data.cpu_error.describe()})")

    return report


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def _site_hosts(site: dict[str, Any]) -> set[str]:
    hosts = {str(site.get("host") or "")}
    hosts |= {str(rule.get("host") or "") for rule in site.get("rules") or []}
    hosts.add(str((site.get("ruleset") or {}).get("zone_name") or ""))
    return {h.lower().strip(".") for h in hosts if h}


def fetch_rum(client: CloudflareClient, site_tags: list[str], window: ReportWindow) -> dict[str, dict[str, dict[date, float]]]:
    """Web Analytics のページビュー（count）と訪問数（sum.visits）。siteTag -> {pageviews, visits} -> day。"""
    nodes = []
    for i, tag in enumerate(site_tags):
        for day in window.days:
            nodes.append(f'{_alias(f"s{i}_", day)}: rumPageloadEventsAdaptiveGroups(limit: 1, filter: {{AND: [{{{_day_filter(window, day)}}}, {{siteTag: "{tag}"}}]}}) {{ count sum {{ visits }} }}')
    result = client.graphql(_account_query(nodes), "GraphQL rumPageloadEventsAdaptiveGroups") if nodes else {}
    out: dict[str, dict[str, dict[date, float]]] = {}
    for i, tag in enumerate(site_tags):
        pv: dict[date, float] = {}
        visits: dict[date, float] = {}
        for day in window.days:
            rows = result.get(_alias(f"s{i}_", day)) or []
            pv[day] = float(sum(r.get("count") or 0 for r in rows))
            visits[day] = float(sum((r.get("sum") or {}).get("visits") or 0 for r in rows))
        out[tag] = {"pageviews": pv, "visits": visits}
    return out


def collect_pages(client: CloudflareClient, window: ReportWindow, exclusions: Exclusions) -> ServiceReport:
    report = ServiceReport("Cloudflare", "Pages", "pages")
    report.notes.append("PVはWeb Analyticsの計測値で、HTTPリクエスト数ではありません")
    try:
        projects = client.rest_paginated(f"/accounts/{client.account_id}/pages/projects", "REST pages/projects", per_page=10)
    except FetchError as exc:
        report.error = exc
        return report
    projects = [p for p in projects if not exclusions.excluded("pages", p.get("name", ""), p.get("id", ""))]

    functions: WorkersData | FetchError = WorkersData()
    if any(p.get("production_script_name") and p.get("uses_functions") is not False for p in projects):
        try:
            functions = fetch_pages_functions_data(client, window)
            expected = {p.get("production_script_name") for p in projects}
            unmatched = sorted(set(functions.requests) - expected)
            if unmatched:
                logger.info("pages functions scriptName without project: %s", unmatched[:20])
        except FetchError as exc:
            functions = exc
            report.notes.append(f"Functions取得失敗 ({exc.describe()})")

    # Web Analytics サイトとプロジェクトのドメインを突き合わせる
    rum: dict[str, dict[str, dict[date, float]]] | None = None
    rum_error: FetchError | None = None
    project_site: dict[str, str] = {}
    try:
        sites = client.rest_paginated(f"/accounts/{client.account_id}/rum/site_info/list", "REST rum/site_info", per_page=100)
        for project in projects:
            domains = {d.lower().strip(".") for d in project.get("domains") or []}
            if project.get("subdomain"):
                domains.add(project["subdomain"].lower())
            for site in sites:
                tag = str(site.get("site_tag") or "")
                if SAFE_TAG.fullmatch(tag) and domains & _site_hosts(site):
                    project_site[project["name"]] = tag
                    break
        if project_site:
            rum = fetch_rum(client, sorted(set(project_site.values())), window)
    except FetchError as exc:
        rum_error = exc
        report.notes.append(f"Web Analytics取得失敗 ({exc.describe()})")

    for project in sorted(projects, key=lambda p: p.get("name", "")):
        name = project.get("name", "")
        resource = Resource(name)
        custom = [d for d in project.get("domains") or [] if not d.endswith(".pages.dev")]
        resource.notes.append(f"独自ドメイン: {', '.join(custom)}" if custom else "独自ドメインなし（*.pages.dev のみ）")
        # activity=None（計測手段なし）のプロジェクトは非アクティブ扱いせず常に表示する
        activity: float | None = None
        site_tag = project_site.get(name)
        if rum is not None and site_tag is not None and site_tag in rum:
            pv = sum_metric("PV(Web Analytics)", rum[site_tag]["pageviews"], window, approx=True)
            visits = sum_metric("訪問数(Web Analytics)", rum[site_tag]["visits"], window, approx=True)
            resource.metrics += [pv, visits]
            activity = pv.value or 0.0
        elif rum_error is None:
            resource.notes.append("Web Analytics未設定のためPV取得不可")

        script = project.get("production_script_name")
        uses_functions = project.get("uses_functions")
        if isinstance(functions, FetchError):
            if uses_functions is not False:
                resource.notes.append(f"Functions取得失敗 ({functions.kind.value})")
        elif script and (uses_functions or script in functions.requests):
            metrics, fn_activity = _invocation_metrics(functions, script, window, prefix="Functions ")
            resource.metrics += metrics
            activity = (activity or 0.0) + fn_activity
        elif uses_functions is False:
            resource.notes.append("Functions未使用")
        resource.activity = activity
        report.resources.append(resource)

    return report


# ---------------------------------------------------------------------------
# D1
# ---------------------------------------------------------------------------


def collect_d1(client: CloudflareClient, window: ReportWindow, exclusions: Exclusions, previous_sizes: dict[str, float]) -> tuple[ServiceReport, dict[str, float]]:
    report = ServiceReport("Cloudflare", "D1", "d1")
    try:
        databases = client.rest_paginated(f"/accounts/{client.account_id}/d1/database", "REST d1/database", per_page=1000)
    except FetchError as exc:
        report.error = exc
        return report, {}
    databases = [db for db in databases if not exclusions.excluded("d1", db.get("name", ""), db.get("uuid", ""))]
    sizes = {db["uuid"]: float(db["file_size"]) for db in databases if db.get("file_size") is not None}
    if not databases:
        return report, sizes

    fields = ("readQueries", "writeQueries", "rowsRead", "rowsWritten")
    series: dict[str, dict[str, dict[date, float]]] = {}
    try:
        nodes = [
            f"{_alias('d', day)}: d1AnalyticsAdaptiveGroups(limit: 10000, filter: {{{_day_filter(window, day, 'datetimeHour_geq', 'datetimeHour_leq', timedelta(hours=1))}}}) "
            f"{{ sum {{ {' '.join(fields)} }} dimensions {{ databaseId }} }}"
            for day in window.days
        ]
        result = client.graphql(_account_query(nodes), "GraphQL d1AnalyticsAdaptiveGroups")
        for day in window.days:
            for row in result.get(_alias("d", day)) or []:
                per_db = series.setdefault(row["dimensions"]["databaseId"], {f: {} for f in fields})
                for f in fields:
                    per_db[f][day] = per_db[f].get(day, 0.0) + float(row["sum"].get(f) or 0)
    except FetchError as exc:
        report.error = exc
        # 容量は REST から取得できているので保存は継続する
        return report, sizes

    labels = {"rowsRead": "読み取り行数", "rowsWritten": "書き込み行数", "readQueries": "読み取りクエリ数", "writeQueries": "書き込みクエリ数"}
    for db in sorted(databases, key=lambda d: d.get("name", "")):
        uuid = db["uuid"]
        per_db = series.get(uuid, {f: {} for f in fields})
        metrics = [sum_metric(labels[f], per_db[f], window, approx=True) for f in ("rowsRead", "rowsWritten", "readQueries", "writeQueries")]
        metrics.append(Metric("容量(取得時点)", sizes.get(uuid), previous_sizes.get(uuid), unit="bytes", prev_label="前回比", baseline_label=None))
        activity = sum(m.value or 0.0 for m in metrics[2:4])
        report.resources.append(Resource(db.get("name") or uuid, metrics, activity=activity))

    return report, sizes


# ---------------------------------------------------------------------------


@dataclass
class CloudflareResult:
    reports: list[ServiceReport]
    d1_sizes: dict[str, float]


def collect_all(
    token: str | None,
    account_id: str | None,
    window: ReportWindow,
    exclusions: Exclusions,
    previous_d1_sizes: dict[str, float],
    client: CloudflareClient | None = None,
) -> CloudflareResult:
    if client is None:
        if not token or not account_id:
            missing = [n for n, v in (("CLOUDFLARE_API_TOKEN", token), ("CLOUDFLARE_ACCOUNT_ID", account_id)) if not v]
            error = FetchError(ErrorKind.CONFIG, f"{', '.join(missing)} が未設定")
            return CloudflareResult([ServiceReport("Cloudflare", "Cloudflare", "cloudflare", error=error)], {})
        client = CloudflareClient(token, account_id)

    workers: WorkersData | FetchError
    try:
        workers = fetch_workers_data(client, window)
    except FetchError as exc:
        workers = exc

    reports: list[ServiceReport] = []
    d1_sizes: dict[str, float] = {}
    steps: list[tuple[str, Callable[[], ServiceReport]]] = [
        ("Workers", lambda: collect_workers(client, workers, window, exclusions)),
        ("Pages", lambda: collect_pages(client, window, exclusions)),
    ]
    for name, step in steps:
        try:
            reports.append(step())
        except Exception as exc:  # 想定外の例外でも他サービスの集計は継続
            logger.exception("cloudflare collector failed: %s", name)
            reports.append(ServiceReport("Cloudflare", name, name.lower(), error=FetchError(ErrorKind.UNKNOWN, f"{name} ({type(exc).__name__})")))
    try:
        d1_report, d1_sizes = collect_d1(client, window, exclusions, previous_d1_sizes)
        reports.append(d1_report)
    except Exception as exc:
        logger.exception("cloudflare collector failed: D1")
        reports.append(ServiceReport("Cloudflare", "D1", "d1", error=FetchError(ErrorKind.UNKNOWN, f"D1 ({type(exc).__name__})")))
    return CloudflareResult(reports, d1_sizes)
