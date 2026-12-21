"""月次の棚卸レポート：その月に一度もアクセスのなかったリソースを報告する。

各サービスの Analytics API は保持期間が短いものがある（D1 は約31日）ため、月末にまとめて
問い合わせるのではなく、日次実行のたびにリソースごとのアクティビティを状態アイテムへ
累積しておき、月の最終日分の日次実行（翌月1日）でその累積から報告する。
追加の API 呼び出し・追加テーブルは発生しない。
"""

from __future__ import annotations

import calendar
import copy
from datetime import date, timedelta
from typing import Any

from discord_report import COLOR_SUMMARY, DEFAULT_MAX_MESSAGES, _fields, _limit_messages, _make_embeds, _pack
from usage_model import ServiceReport

SEP = "|"
COLOR_MONTHLY = 0x95A5A6


def resource_key(service: ServiceReport, name: str) -> str:
    return SEP.join((service.provider, service.title, name))


def daily_activity(services: list[ServiceReport]) -> dict[str, float | None]:
    """リソースごとの対象日アクティビティ。None は計測不可（取得失敗・計測手段なし）。

    リソース一覧の取得自体に失敗したサービスは含めない（その日は観測なし扱い）。
    """
    result: dict[str, float | None] = {}
    for service in services:
        if service.error is not None:
            continue
        for resource in service.resources:
            result[resource_key(service, resource.name)] = None if resource.error is not None else resource.activity
    return result


def accumulate(previous: dict[str, Any] | None, day: date, activities: dict[str, float | None]) -> dict[str, Any]:
    """月単位の累積に1日分を加える。同じ日を2回加えない（force での再実行対策）。"""
    month = day.strftime("%Y-%m")
    acc = copy.deepcopy(previous) if previous and previous.get("month") == month else {"month": month, "days": [], "activity": {}, "observed": {}}
    if day.isoformat() in acc["days"]:
        return acc
    acc["days"] = sorted([*acc["days"], day.isoformat()])
    for key, value in activities.items():
        acc["activity"].setdefault(key, 0.0)
        acc["observed"].setdefault(key, 0)
        if value is not None:
            acc["activity"][key] += value
            acc["observed"][key] += 1
    return acc


def is_month_end(day: date) -> bool:
    return (day + timedelta(days=1)).month != day.month


def build_messages(acc: dict[str, Any], current_keys: set[str], max_messages: int = DEFAULT_MAX_MESSAGES) -> list[dict[str, Any]]:
    year, month = (int(x) for x in acc["month"].split("-"))
    days_in_month = calendar.monthrange(year, month)[1]
    days = acc.get("days") or []
    observed_days = len(days)

    unused: dict[str, list[str]] = {}
    unmeasured: dict[str, list[str]] = {}
    total = 0
    for key in sorted(acc.get("activity", {})):
        provider, title, name = key.split(SEP, 2)
        group = f"{provider} / {title}"
        total += 1
        suffix = "" if key in current_keys else "（削除済み）"
        observed = int(acc.get("observed", {}).get(key, 0))
        if observed == 0:
            unmeasured.setdefault(group, []).append(f"{name}{suffix}")
        elif acc["activity"][key] == 0:
            partial = f"（{observed}/{observed_days}日分）" if observed < observed_days else ""
            unused.setdefault(group, []).append(f"{name}{partial}{suffix}")

    unused_count = sum(len(v) for v in unused.values())
    description_lines = [
        f"**対象月: {year}年{month}月**（JST）",
        f"集計日数: {observed_days}/{days_in_month}日" + (f"（{days[0]}〜{days[-1]}）" if days else ""),
        f"**一度もアクセスのなかったリソース: {unused_count}件** / 監視対象 {total}件",
        "判定基準: Lambda=実行回数、API Gateway=リクエスト数、DynamoDB=消費容量+成功リクエスト、Workers/Pages Functions=リクエスト数、Pages=PV、D1=クエリ数",
    ]
    if observed_days < days_in_month:
        description_lines.append("_日次レポートが実行されなかった日はアクセスを確認できていません_")

    fields: list[dict[str, Any]] = []
    for group, names in unused.items():
        fields += _fields(f"{group}（{len(names)}件）", names)
    if not unused:
        fields += _fields("結果", ["未使用のリソースはありません"])
    if unmeasured:
        lines = [f"{group}: {', '.join(names)}" for group, names in unmeasured.items()]
        fields += _fields("❔ アクセスを計測できなかったリソース", lines)

    embeds = _make_embeds(f"📦 月次棚卸レポート {year}年{month}月", COLOR_MONTHLY if unused else COLOR_SUMMARY, "\n".join(description_lines), fields)
    messages = _limit_messages(_pack(embeds), max(1, max_messages))
    return [{"embeds": m, "allowed_mentions": {"parse": []}} for m in messages]
