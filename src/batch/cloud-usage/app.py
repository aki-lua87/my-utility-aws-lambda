"""Cloudflare / AWS の日次利用状況を集計して Discord に通知する Lambda。

毎日 12:00 JST に実行し、前日（JST 0:00〜24:00）を集計する。

イベントで以下を指定可能（手動実行用）:
- {"date": "YYYY-MM-DD"}: 集計対象日を指定
- {"dry_run": true}: Discord に送信せず、ペイロードを返す（状態も保存しない）
- {"force": true}: 同じ対象日を通知済みでも再送する（月次レポートも月末分なら再送）
- {"monthly": true}: 月末でなくても、その時点までの累積で月次棚卸レポートを送る（確認用）

月の最終日を集計する実行（毎月1日）では、日次レポートに続けて月次棚卸レポート
（その月に一度もアクセスのなかったリソース）を送る。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import aws_metrics
import boto3
import cloudflare_metrics
import discord_report
import monthly_report
from usage_model import Exclusions, ReportWindow, ServiceReport

logger = logging.getLogger()
logger.setLevel(logging.INFO)

STATE_KEY = {"p_key": "CLOUD_USAGE", "s_key": "STATE"}


class ConfigError(RuntimeError):
    pass


@dataclass
class Settings:
    discord_webhook_url: str
    cloudflare_api_token: str | None
    cloudflare_account_id: str | None
    aws_regions: list[str]
    exclusions: Exclusions
    hide_inactive: bool
    table_name: str | None
    max_messages: int
    show_lambda_details: bool = False
    notes: list[str] = field(default_factory=list)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _load_secrets() -> tuple[dict[str, Any], str | None]:
    """SSM SecureString（JSON）から機密情報を取得する。失敗理由は返すが値はログに出さない。"""
    parameter = os.environ.get("CONFIG_PARAMETER")
    if not parameter:
        return {}, None
    try:
        raw = boto3.client("ssm").get_parameter(Name=parameter, WithDecryption=True)["Parameter"]["Value"]
        value = json.loads(raw)
        if not isinstance(value, dict):
            return {}, "SSMパラメータがJSONオブジェクトではありません"
        return value, None
    except json.JSONDecodeError:
        return {}, "SSMパラメータのJSON解析に失敗"
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        return {}, f"SSMパラメータ取得失敗 ({code})"


def load_settings() -> Settings:
    secrets, secret_error = _load_secrets()
    webhook = secrets.get("discord_webhook_url") or os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook:
        # 通知先が無い場合はレポートを届けられないため、実行失敗として検知させる
        raise ConfigError(f"Discord Webhook URL が未設定です{f' ({secret_error})' if secret_error else ''}")
    regions = [r.strip() for r in (os.environ.get("AWS_REGIONS") or os.environ.get("AWS_REGION", "ap-northeast-1")).split(",") if r.strip()]
    self_function = os.environ.get("AWS_LAMBDA_FUNCTION_NAME") if _bool(os.environ.get("EXCLUDE_SELF"), True) else None
    try:
        max_messages = int(os.environ.get("MAX_DISCORD_MESSAGES", discord_report.DEFAULT_MAX_MESSAGES))
    except ValueError:
        max_messages = discord_report.DEFAULT_MAX_MESSAGES
    settings = Settings(
        discord_webhook_url=webhook,
        cloudflare_api_token=secrets.get("cloudflare_api_token") or os.environ.get("CLOUDFLARE_API_TOKEN"),
        cloudflare_account_id=os.environ.get("CLOUDFLARE_ACCOUNT_ID") or secrets.get("cloudflare_account_id"),
        aws_regions=list(dict.fromkeys(regions)),
        exclusions=Exclusions(os.environ.get("EXCLUDED_RESOURCES", ""), self_function),
        hide_inactive=_bool(os.environ.get("HIDE_INACTIVE_RESOURCES")),
        table_name=os.environ.get("TABLE_NAME") or None,
        max_messages=max_messages,
        show_lambda_details=_bool(os.environ.get("SHOW_LAMBDA_DETAILS")),
    )
    if secret_error:
        settings.notes.append(f"⚠️ {secret_error}（環境変数の値で継続）")
    return settings


# ---------------------------------------------------------------------------
# 状態（既存 DynamoDB テーブルの1アイテムのみ使用）
# ---------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _dynamo(value: Any) -> Any:
    """DynamoDB は float を受け付けないため Decimal に変換する。"""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dynamo(v) for v in value]
    return value


class StateStore:
    def __init__(self, table_name: str) -> None:
        self.table = boto3.resource("dynamodb").Table(table_name)

    def load(self) -> dict[str, Any]:
        item = self.table.get_item(Key=STATE_KEY).get("Item") or {}
        return _plain(item)

    def save(self, state: dict[str, Any]) -> None:
        item = {**STATE_KEY, **state, "updated_at": datetime.now(UTC).isoformat()}
        self.table.put_item(Item=_dynamo(item))


def build_inventory(services: list[ServiceReport]) -> dict[str, list[str]]:
    """リソース一覧の取得に成功したサービスのみをインベントリとして記録する。"""
    inventory: dict[str, list[str]] = {}
    for service in services:
        if service.error is None:
            inventory.setdefault(service.inventory_key, [])
            inventory[service.inventory_key] += [r.name for r in service.resources]
    return {k: sorted(set(v)) for k, v in inventory.items()}


def diff_inventory(previous: dict[str, list[str]], current: dict[str, list[str]]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    added, removed = {}, {}
    for key in current.keys() & previous.keys():
        new = sorted(set(current[key]) - set(previous[key]))
        gone = sorted(set(previous[key]) - set(current[key]))
        if new:
            added[key] = new
        if gone:
            removed[key] = gone
    return added, removed


def resolve_window(event: dict[str, Any], now: datetime | None = None) -> ReportWindow:
    if event.get("date"):
        return ReportWindow(date.fromisoformat(str(event["date"])))
    return ReportWindow.for_run(now or datetime.now(UTC))


# ---------------------------------------------------------------------------


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    event = event if isinstance(event, dict) else {}
    dry_run = bool(event.get("dry_run"))
    force = bool(event.get("force"))
    settings = load_settings()
    window = resolve_window(event)
    logger.info("cloud usage report: target=%s regions=%s dry_run=%s", window.target, settings.aws_regions, dry_run)

    report_notes = list(settings.notes)
    store: StateStore | None = None
    state: dict[str, Any] = {}
    if settings.table_name:
        try:
            store = StateStore(settings.table_name)
            state = store.load()
            state.pop("updated_at", None)
        except Exception as exc:
            logger.warning("state load failed: %s", type(exc).__name__)
            report_notes.append("⚠️ 前回状態の読み込みに失敗（リソース増減・D1容量の前回比なし）")
            store = None

    if not force and not dry_run and state.get("last_reported_date") == window.target.isoformat():
        # 日次は送信済み。月次の送信だけ失敗していた場合（リトライ時）は保存済みの累積から月次のみ送る
        acc = state.get("monthly") or {}
        if monthly_report.is_month_end(window.target) and acc.get("month") == window.target.strftime("%Y-%m") and state.get("last_monthly_report") != acc.get("month"):
            current = set(acc.get("activity", {}))  # 現存判定は前回保存時の一覧で代用
            discord_report.post_messages(settings.discord_webhook_url, monthly_report.build_messages(acc, current, settings.max_messages))
            if store is not None:
                store.save({**state, "last_monthly_report": acc["month"]})
            return {"statusCode": 200, "body": json.dumps({"skipped": True, "monthly_resent": acc["month"]})}
        logger.info("already reported for %s; skipping", window.target)
        return {"statusCode": 200, "body": json.dumps({"skipped": True, "target": window.target.isoformat()})}

    services: list[ServiceReport] = []
    cf = cloudflare_metrics.collect_all(
        settings.cloudflare_api_token,
        settings.cloudflare_account_id,
        window,
        settings.exclusions,
        {k: float(v) for k, v in (state.get("d1_sizes") or {}).items()},
    )
    services += cf.reports
    services += aws_metrics.collect_all(settings.aws_regions, window, settings.exclusions)

    inventory = build_inventory(services)
    previous_inventory = state.get("inventory") or {}
    added, removed = diff_inventory(previous_inventory, inventory)
    if settings.table_name and not previous_inventory and store is not None:
        report_notes.append("初回実行のため監視対象の増減は次回から表示します")

    hidden_details = set() if settings.show_lambda_details else {"lambda"}
    report = discord_report.Report(window, services, settings.hide_inactive, added, removed, report_notes, hidden_details)
    payloads = discord_report.build_messages(report, settings.max_messages)

    # 月次棚卸用の累積（状態が使えない場合は当日分のみ）
    activities = monthly_report.daily_activity(services)
    monthly = monthly_report.accumulate(state.get("monthly"), window.target, activities)
    month_end = monthly_report.is_month_end(window.target)
    send_monthly = bool(event.get("monthly")) or (month_end and (force or state.get("last_monthly_report") != monthly["month"]))
    monthly_payloads = monthly_report.build_messages(monthly, set(activities), settings.max_messages) if send_monthly else []

    failures = sum(1 for s in services if s.error is not None) + sum(1 for s in services for r in s.resources if r.error is not None)
    summary = {"target": window.target.isoformat(), "messages": len(payloads), "monthly_messages": len(monthly_payloads), "services": len(services), "failures": failures}

    if dry_run:
        return {"statusCode": 200, "body": json.dumps({**summary, "payloads": payloads, "monthly_payloads": monthly_payloads}, ensure_ascii=False)}

    # 通知失敗は例外のまま送出し、Lambda の実行失敗（Errors メトリクス / 非同期リトライ）として検知させる
    discord_report.post_messages(settings.discord_webhook_url, payloads)
    logger.info("report posted: %s", summary)

    new_state = {
        **state,
        "last_reported_date": window.target.isoformat(),
        "inventory": {**previous_inventory, **inventory},  # 取得失敗したサービスは前回値を維持
        "d1_sizes": cf.d1_sizes or state.get("d1_sizes") or {},  # 取得失敗時は前回値を維持
        "monthly": monthly,
    }
    new_state.pop("p_key", None)
    new_state.pop("s_key", None)
    _save(store, new_state)

    if monthly_payloads:
        discord_report.post_messages(settings.discord_webhook_url, monthly_payloads)
        logger.info("monthly report posted: %s", monthly["month"])
        if month_end:
            _save(store, {**new_state, "last_monthly_report": monthly["month"]})
    return {"statusCode": 200, "body": json.dumps(summary)}


def _save(store: StateStore | None, state: dict[str, Any]) -> None:
    if store is None:
        return
    try:
        store.save(state)
    except Exception as exc:
        logger.warning("state save failed: %s", type(exc).__name__)
