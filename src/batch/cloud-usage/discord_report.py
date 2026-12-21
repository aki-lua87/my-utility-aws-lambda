"""日次レポートを Discord Embed に整形し、Webhook に送信する。

Discord の制限（https://discord.com/developers/docs/resources/message#embed-object-embed-limits）:
タイトル 256 / 説明 4096 / フィールド 25個 / フィールド名 256 / フィールド値 1024 /
フッター 2048 / 1メッセージ内の Embed 合計 6000 文字 / 1メッセージ 10 Embed
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests
from usage_model import Metric, ReportWindow, Resource, ServiceReport

logger = logging.getLogger(__name__)

TITLE_LIMIT = 256
DESCRIPTION_LIMIT = 4096
FIELD_LIMIT = 25
FIELD_NAME_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
MESSAGE_CHAR_LIMIT = 6000
EMBED_CHAR_BUDGET = 5500  # 1 Embed あたりの目安（メッセージ上限 6000 に余裕を持たせる）
EMBEDS_PER_MESSAGE = 10
DEFAULT_MAX_MESSAGES = 10

COLOR_SUMMARY = 0x5865F2
COLOR_WARNING = 0xE67E22
COLOR_FAILURE = 0xE74C3C
COLOR_PROVIDER = {"AWS": 0xFF9900, "Cloudflare": 0xF38020}
WEEKDAYS = "月火水木金土日"


class NotificationError(RuntimeError):
    """Discord 通知の失敗（Lambda を失敗させるため送出する）。Webhook URL は含めない。"""


@dataclass
class Report:
    window: ReportWindow
    services: list[ServiceReport]
    hide_inactive: bool = False
    added: dict[str, list[str]] = field(default_factory=dict)
    removed: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    hidden_details: set[str] = field(default_factory=set)  # 詳細欄を出さないサービスキー（例: lambda）


# ---------------------------------------------------------------------------
# 数値整形
# ---------------------------------------------------------------------------


def fmt_value(value: float | None, unit: str) -> str:
    if value is None:
        return "データなし"
    if unit == "ms":
        return f"{value:,.2f} ms" if value < 10 else f"{value:,.1f} ms"
    if unit == "bytes":
        size = float(value)
        for suffix in ("B", "KB", "MB", "GB"):
            if size < 1024 or suffix == "GB":
                return f"{size:,.0f} {suffix}" if suffix == "B" else f"{size:,.2f} {suffix}"
            size /= 1024
    if unit == "cu":
        return f"{value:,.1f}"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


def fmt_change(current: float | None, base: float | None, label: str) -> str:
    """増減率。比較元が 0 の場合はゼロ除算せず表記で区別する。"""
    if current is None or base is None:
        return f"{label} —"
    if base == 0:
        return f"{label} ±0" if current == 0 else f"{label} ↑(比較元0)"
    return f"{label} {(current - base) / base * 100:+.1f}%"


def metric_line(metric: Metric) -> str:
    value = fmt_value(metric.value, metric.unit)
    if metric.approx and metric.value is not None:
        value = f"≈{value}"
    parts = [p for p in (metric.extra,) if p]
    if metric.value is not None:
        parts.append(fmt_change(metric.value, metric.prev, metric.prev_label))
        if metric.baseline_label:
            parts.append(fmt_change(metric.value, metric.baseline, metric.baseline_label))
    if metric.note:
        parts.append(metric.note)
    prefix = "⚠️ " if metric.alerting else ""
    suffix = f" ({' / '.join(parts)})" if parts else ""
    return f"{prefix}{metric.label}: **{value}**{suffix}"


def metric_lines(metrics: list[Metric]) -> list[str]:
    """エラー・スロットリング系はリソース・サービス欄には出さない。

    1件以上発生したものだけをサマリーの「⚠️ エラー・スロットリング」欄にまとめて表示する（_alerts）。
    データなし（None）の指標は省略しないので、0 件と区別できる。
    """
    return [metric_line(m) for m in metrics if not m.alert]


def resource_lines(resource: Resource) -> list[str]:
    if resource.error is not None:
        return [f"❌ 取得失敗 — {resource.error.describe()}"]
    return metric_lines(resource.metrics) + [f"_{n}_" for n in resource.notes]


# ---------------------------------------------------------------------------
# Embed 組み立て・分割
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _chunk_lines(lines: list[str], limit: int) -> list[str]:
    """行単位で limit 文字以内のチャンクに分割する（1行が長すぎる場合は切り詰め）。"""
    chunks: list[str] = []
    current = ""
    for line in lines:
        line = _truncate(line, limit)
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks or ["—"]


def _fields(name: str, lines: list[str]) -> list[dict[str, Any]]:
    chunks = _chunk_lines(lines, FIELD_VALUE_LIMIT)
    return [{"name": _truncate(name if i == 0 else f"{name} (続き)", FIELD_NAME_LIMIT), "value": chunk, "inline": False} for i, chunk in enumerate(chunks)]


def embed_length(embed: dict[str, Any]) -> int:
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))
    total += len((embed.get("footer") or {}).get("text", ""))
    return total


def _make_embeds(title: str, color: int, description: str, fields: list[dict[str, Any]], footer: str = "") -> list[dict[str, Any]]:
    """フィールド数・文字数の上限に収まるよう複数の Embed に分割する。"""
    title = _truncate(title, TITLE_LIMIT - 8)
    description = _truncate(description, DESCRIPTION_LIMIT)

    def new_embed(first: bool) -> dict[str, Any]:
        embed: dict[str, Any] = {"title": title if first else f"{title} (続き)", "color": color, "fields": []}
        if first and description:
            embed["description"] = description
        if footer:
            embed["footer"] = {"text": _truncate(footer, 2048)}
        return embed

    embeds = [new_embed(True)]
    for f in fields:
        current = embeds[-1]
        size = len(f["name"]) + len(f["value"])
        if len(current["fields"]) >= FIELD_LIMIT or (current["fields"] and embed_length(current) + size > EMBED_CHAR_BUDGET):
            current = new_embed(False)
            embeds.append(current)
        current["fields"].append(f)
    return embeds


def _pack(embeds: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    messages: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for embed in embeds:
        length = embed_length(embed)
        if current and (len(current) >= EMBEDS_PER_MESSAGE or size + length > MESSAGE_CHAR_LIMIT):
            messages.append(current)
            current, size = [], 0
        current.append(embed)
        size += length
    if current:
        messages.append(current)
    return messages


def _limit_messages(messages: list[list[dict[str, Any]]], max_messages: int) -> list[list[dict[str, Any]]]:
    if len(messages) <= max_messages:
        return messages
    omitted = sum(len(m) for m in messages[max_messages:])
    kept = messages[:max_messages]
    last = kept[-1]
    notice = {"title": "⚠️ 通知量の上限により省略", "color": COLOR_WARNING, "description": f"以降の {omitted}+ 件の Embed を省略しました。MAX_DISCORD_MESSAGES の調整や除外設定を検討してください。"}
    last.pop()
    omitted += 1
    while last and (len(last) >= EMBEDS_PER_MESSAGE or sum(embed_length(e) for e in last) + embed_length(notice) > MESSAGE_CHAR_LIMIT):
        last.pop()
        omitted += 1
    notice["description"] = f"以降の約 {omitted} 件の Embed を省略しました。MAX_DISCORD_MESSAGES の調整や除外設定を検討してください。"
    last.append(notice)
    return kept


# ---------------------------------------------------------------------------
# レポート本体
# ---------------------------------------------------------------------------


def _service_overview(service: ServiceReport, hidden_details: set[str] | None = None) -> str:
    if service.error is not None:
        return f"**{service.title}**: ❌ 取得失敗"
    # 合計値・増減はまとめず、各サービス欄のリソース別の値だけで示す
    hidden = "（詳細は非表示）" if hidden_details and service.key in hidden_details else ""
    return f"**{service.title}**: 対象 {len(service.resources)}件{hidden}"


def _alerts(services: list[ServiceReport]) -> list[str]:
    lines = []
    for service in services:
        for resource in service.resources:
            for metric in resource.metrics:
                if metric.alerting:
                    extra = f" ({metric.extra})" if metric.extra else ""
                    approx = "≈" if metric.approx else ""
                    lines.append(f"{service.title} / {resource.name}: {metric.label} {approx}{fmt_value(metric.value, metric.unit)}{extra}")
    return lines


def _failures(services: list[ServiceReport]) -> list[str]:
    lines = []
    for service in services:
        if service.error is not None:
            lines.append(f"{service.provider} {service.title}: {service.error.describe()}")
        for resource in service.resources:
            if resource.error is not None:
                lines.append(f"{service.title} / {resource.name}: {resource.error.describe()}")
        lines += [f"{service.title}: {n}" for n in service.notes if "取得失敗" in n]
    return lines


def build_summary_embeds(report: Report) -> list[dict[str, Any]]:
    w = report.window
    target = f"{w.target.isoformat()}({WEEKDAYS[w.target.weekday()]})"
    description = "\n".join(
        [
            f"**集計対象日: {target}** JST 0:00〜24:00",
            f"前日比: {w.previous.isoformat()} との比較 / 7日平均比: {w.baseline_days[0].isoformat()}〜{w.baseline_days[-1].isoformat()} の日平均との比較",
            "`≈` はサンプリングに基づく推定値。異なるサービスのリクエスト数は合算していません。",
            *report.notes,
        ]
    )
    fields: list[dict[str, Any]] = []
    for provider in ("Cloudflare", "AWS"):
        services = [s for s in report.services if s.provider == provider]
        if services:
            fields += _fields(f"{'🟠' if provider == 'Cloudflare' else '🟧'} {provider}", [_service_overview(s, report.hidden_details) for s in services])

    alerts = _alerts(report.services)
    fields += _fields("⚠️ エラー・スロットリング", alerts or ["なし"])
    failures = _failures(report.services)
    fields += _fields("❌ データ取得に失敗したサービス", failures or ["なし"])

    changes = [f"🆕 {k}: {', '.join(v)}" for k, v in report.added.items() if v]
    changes += [f"🗑️ {k}: {', '.join(v)}" for k, v in report.removed.items() if v]
    if changes:
        fields += _fields("🔄 監視対象の増減", changes)

    color = COLOR_FAILURE if failures else COLOR_WARNING if alerts else COLOR_SUMMARY
    return _make_embeds("☁️ クラウド利用状況 日次レポート", color, description, fields)


def build_service_embeds(service: ServiceReport, hide_inactive: bool) -> list[dict[str, Any]]:
    color = COLOR_PROVIDER.get(service.provider, COLOR_SUMMARY)
    title = f"{service.provider} / {service.title}"
    if service.error is not None:
        return _make_embeds(title, COLOR_FAILURE, f"❌ 取得失敗 — {service.error.describe()}", [])

    shown = [r for r in service.resources if not (hide_inactive and r.inactive)]
    hidden = len(service.resources) - len(shown)
    lines = metric_lines(service.summary)
    lines += [f"_{n}_" for n in service.notes]
    if not service.resources:
        lines.append("対象リソースなし")
    if hidden:
        lines.append(f"_アクセスのないリソース {hidden}件を省略_")

    fields: list[dict[str, Any]] = []
    for resource in shown:
        fields += _fields(resource.name, resource_lines(resource))
    return _make_embeds(title, color, "\n".join(lines), fields)


def build_messages(report: Report, max_messages: int = DEFAULT_MAX_MESSAGES) -> list[dict[str, Any]]:
    embeds = build_summary_embeds(report)
    for service in report.services:
        if service.error is None and not service.resources and not service.notes and not service.summary:
            continue  # リソースがないサービスはサマリーのみに表示
        if service.error is None and service.key in report.hidden_details:
            continue  # 詳細非表示（エラー・スロットリングはサマリー欄に出る。取得失敗時は詳細を出す）
        embeds += build_service_embeds(service, report.hide_inactive)
    messages = _limit_messages(_pack(embeds), max(1, max_messages))
    # 名前にメンションが含まれても通知を発生させない
    return [{"embeds": m, "allowed_mentions": {"parse": []}} for m in messages]


# ---------------------------------------------------------------------------
# 送信
# ---------------------------------------------------------------------------


def post_messages(
    webhook_url: str,
    payloads: list[dict[str, Any]],
    session: Any = requests,
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 3,
) -> None:
    """全メッセージを順に送信する。1件でも失敗すれば NotificationError を送出する。"""
    for index, payload in enumerate(payloads, start=1):
        for attempt in range(1, max_attempts + 1):
            try:
                resp = session.post(webhook_url, json=payload, timeout=10)
            except requests.RequestException as exc:
                if attempt == max_attempts:
                    raise NotificationError(f"Discord通知失敗 ({index}/{len(payloads)}通目, {type(exc).__name__})") from None
                sleep(2**attempt)
                continue
            if resp.status_code == 429 and attempt < max_attempts:
                try:
                    wait = float(resp.json().get("retry_after", 1))
                except ValueError:
                    wait = 1.0
                sleep(min(wait, 10.0))
                continue
            if resp.status_code >= 500 and attempt < max_attempts:
                sleep(2**attempt)
                continue
            if not 200 <= resp.status_code < 300:
                raise NotificationError(f"Discord通知失敗 ({index}/{len(payloads)}通目, HTTP {resp.status_code})")
            break
        if index < len(payloads):
            sleep(0.5)  # Webhook のレート制限対策
