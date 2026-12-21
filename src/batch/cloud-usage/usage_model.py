"""クラウド利用状況レポートの共通データモデル・集計期間・エラー分類。"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import Enum

JST = timezone(timedelta(hours=9), "JST")
BASELINE_DAYS = 7


class ErrorKind(Enum):
    PERMISSION = "権限不足"
    RATE_LIMIT = "レート制限"
    TIMEOUT = "タイムアウト"
    CONFIG = "設定不足"
    API = "APIエラー"
    UNKNOWN = "不明なエラー"


class FetchError(Exception):
    """データ取得失敗。message には秘密情報（トークン・Webhook URL）を含めないこと。"""

    def __init__(self, kind: ErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message

    def describe(self) -> str:
        return f"{self.kind.value}: {self.message}"


@dataclass(frozen=True)
class ReportWindow:
    """JST 基準の集計対象日と比較期間。

    - target: 集計対象日（JST 0:00〜翌 0:00）
    - previous: 前日比の比較対象（前々日）
    - baseline_days: 7日平均の比較対象（対象日の直前7日間、対象日を含まない）
    """

    target: date

    @classmethod
    def for_run(cls, now: datetime) -> ReportWindow:
        return cls(now.astimezone(JST).date() - timedelta(days=1))

    @property
    def previous(self) -> date:
        return self.target - timedelta(days=1)

    @property
    def baseline_days(self) -> list[date]:
        return [self.target - timedelta(days=i) for i in range(BASELINE_DAYS, 0, -1)]

    @property
    def days(self) -> list[date]:
        """取得対象の全日（古い順、最後が対象日）。"""
        return [*self.baseline_days, self.target]

    @staticmethod
    def start_utc(day: date) -> datetime:
        return datetime.combine(day, time(0), tzinfo=JST).astimezone(UTC)

    @staticmethod
    def end_utc(day: date) -> datetime:
        return ReportWindow.start_utc(day + timedelta(days=1))


@dataclass
class Metric:
    """1指標。value=None は「取得は成功したがデータ点がない（算出不能）」を意味する。

    取得自体の失敗は Metric ではなく Resource.error / ServiceReport.error で表す。
    """

    label: str
    value: float | None
    prev: float | None = None
    baseline: float | None = None
    unit: str = "count"  # count | ms | cu | bytes
    approx: bool = False  # サンプリング等による推定値
    alert: bool = False  # エラー・スロットリング系（値 > 0 で警告扱い）
    prev_label: str = "前日比"
    baseline_label: str | None = "7日平均比"
    extra: str = ""  # 例: エラー率
    note: str = ""

    @property
    def alerting(self) -> bool:
        return self.alert and bool(self.value)


@dataclass
class Resource:
    name: str
    metrics: list[Metric] = field(default_factory=list)
    activity: float | None = None  # 非アクティブ判定用（取得失敗時は None）
    error: FetchError | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def inactive(self) -> bool:
        return self.error is None and self.activity == 0 and not any(m.alerting for m in self.metrics)


@dataclass
class ServiceReport:
    provider: str  # "AWS" | "Cloudflare"
    service: str  # 表示名
    key: str  # 除外設定・インベントリ用キー（例: lambda, workers）
    region: str = ""
    resources: list[Resource] = field(default_factory=list)
    summary: list[Metric] = field(default_factory=list)
    error: FetchError | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return f"{self.service} ({self.region})" if self.region else self.service

    @property
    def inventory_key(self) -> str:
        return f"{self.provider.lower()}:{self.key}:{self.region}" if self.region else f"{self.provider.lower()}:{self.key}"


# ---------------------------------------------------------------------------
# 日別系列 → Metric 変換
# ---------------------------------------------------------------------------


def sum_metric(label: str, daily: dict[date, float], window: ReportWindow, **kwargs) -> Metric:
    """加算可能な指標。データ点のない日は 0 とみなす（取得は成功している前提）。"""
    value = daily.get(window.target, 0.0)
    prev = daily.get(window.previous, 0.0)
    baseline = sum(daily.get(d, 0.0) for d in window.baseline_days) / BASELINE_DAYS
    return Metric(label, value, prev, baseline, **kwargs)


def ratio_metric(label: str, sums: dict[date, float], counts: dict[date, float], window: ReportWindow, **kwargs) -> Metric:
    """平均値（合計 / 件数）。期間平均は日ごとの平均の平均ではなく件数で重み付けする。"""

    def ratio(days: list[date]) -> float | None:
        total_count = sum(counts.get(d, 0.0) for d in days)
        if not total_count:
            return None
        return sum(sums.get(d, 0.0) for d in days) / total_count

    return Metric(label, ratio([window.target]), ratio([window.previous]), ratio(window.baseline_days), **kwargs)


def max_metric(label: str, daily: dict[date, float], window: ReportWindow, **kwargs) -> Metric:
    """日別最大値。7日比較は日別最大値の平均。"""
    baseline_values = [daily[d] for d in window.baseline_days if d in daily]
    baseline = sum(baseline_values) / len(baseline_values) if baseline_values else None
    kwargs.setdefault("baseline_label", "7日平均(日最大)比")
    return Metric(label, daily.get(window.target), daily.get(window.previous), baseline, **kwargs)


def error_rate(errors: float | None, requests: float | None) -> str:
    if errors is None or not requests:
        return ""
    return f"エラー率 {errors / requests * 100:.2f}%"


# ---------------------------------------------------------------------------
# 除外設定
# ---------------------------------------------------------------------------


class Exclusions:
    """EXCLUDED_RESOURCES のパターン照合。

    カンマ区切り。`service:pattern`（例: `lambda:test-*`）でサービス限定、
    `pattern` のみなら全サービスが対象。fnmatch のワイルドカードを使用可能。
    """

    def __init__(self, raw: str = "", self_function: str | None = None) -> None:
        self.rules: list[tuple[str | None, str]] = []
        for token in (t.strip() for t in raw.split(",")):
            if not token:
                continue
            service, sep, pattern = token.partition(":")
            if sep and service and pattern:
                self.rules.append((service.lower(), pattern))
            else:
                self.rules.append((None, token))
        self.self_function = self_function

    def excluded(self, service_key: str, *identifiers: str) -> bool:
        if service_key == "lambda" and self.self_function and self.self_function in identifiers:
            return True
        for service, pattern in self.rules:
            if service is not None and service != service_key:
                continue
            if any(ident and fnmatch.fnmatchcase(ident, pattern) for ident in identifiers):
                return True
        return False
