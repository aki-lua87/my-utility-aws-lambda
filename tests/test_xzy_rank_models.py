import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


@pytest.fixture(scope="module")
def xzy_app():
    app_path = Path(__file__).parent.parent / "src" / "batch" / "xzy-rank" / "app.py"
    spec = importlib.util.spec_from_file_location("xzy_rank_models_app", app_path)
    module = importlib.util.module_from_spec(spec)
    with (
        patch.dict(os.environ, {"ANALYSIS_ENABLED": "true"}),
        patch.dict(sys.modules, {"bs4": Mock(BeautifulSoup=Mock())}),
        patch("boto3.resource") as resource,
        patch("boto3.client"),
    ):
        resource.return_value.Table.return_value = Mock()
        spec.loader.exec_module(module)
    module.analysis_enabled = True
    return module


def test_load_analysis_models_defaults(xzy_app, monkeypatch):
    monkeypatch.delenv("ANALYSIS_MODELS", raising=False)

    models = xzy_app.load_analysis_models()

    assert models == [
        {
            "key": "claude-sonnet-4-6",
            "display_name": "Claude Sonnet 4.6",
            "model_id": "jp.anthropic.claude-sonnet-4-6",
        }
    ]


def test_analysis_prompt_prioritizes_high_ban_rate_characters(xzy_app):
    prompt = xzy_app.build_analysis_prompt([], [])

    assert "## 高BAN率キャラ評価" in prompt
    assert "BAN率が上位3体" in prompt
    assert "出場率が1.1%未満でも対象外にしない" in prompt
    assert "同じキャラクターを複数の項目で重複して詳述せず" in prompt


def test_load_analysis_models_can_add_remove_and_reorder(xzy_app, monkeypatch):
    configured = [
        {"key": "second", "display_name": "Second", "model_id": "model-2"},
        {"key": "first", "display_name": "First", "model_id": "model-1"},
    ]
    monkeypatch.setenv("ANALYSIS_MODELS", json.dumps(configured))

    assert xzy_app.load_analysis_models() == configured


def test_load_analysis_models_rejects_duplicate_keys(xzy_app, monkeypatch):
    monkeypatch.setenv(
        "ANALYSIS_MODELS",
        json.dumps(
            [
                {"key": "same", "display_name": "One", "model_id": "model-1"},
                {"key": "same", "display_name": "Two", "model_id": "model-2"},
            ]
        ),
    )

    with pytest.raises(ValueError, match="Duplicate"):
        xzy_app.load_analysis_models()


def test_analyze_with_models_runs_all_and_preserves_config_order(xzy_app):
    models = [
        {"key": "slow", "display_name": "Slow", "model_id": "slow-id"},
        {"key": "fast", "display_name": "Fast", "model_id": "fast-id"},
    ]

    def analyze(model, current, previous, notes, previous_analysis):
        assert previous_analysis == f"previous-{model['key']}-120"
        return f"analysis-{model['key']}"

    with (
        patch.object(
            xzy_app,
            "get_last_analysis",
            side_effect=lambda model, list_id: f"previous-{model['key']}-{list_id}",
        ),
        patch.object(xzy_app, "analyze_with_bedrock", side_effect=analyze),
    ):
        results = xzy_app.analyze_with_models(models, [], [], 120, None)

    assert [result["model"]["key"] for result in results] == ["slow", "fast"]
    assert [result["analysis"] for result in results] == [
        "analysis-slow",
        "analysis-fast",
    ]


def test_analyze_with_bedrock_uses_configured_model_and_text_block(xzy_app):
    model = {
        "key": "luna",
        "display_name": "GPT-5.6 Luna",
        "model_id": "global.openai.gpt-5.6-luna",
    }
    xzy_app.bedrock = Mock()
    xzy_app.bedrock.converse.return_value = {
        "output": {
            "message": {
                "content": [
                    {"reasoningContent": {"reasoningText": {"text": "hidden"}}},
                    {"text": "visible analysis"},
                ]
            }
        }
    }

    result = xzy_app.analyze_with_bedrock(model, [], [])

    assert result == "visible analysis"
    assert xzy_app.bedrock.converse.call_args.kwargs["modelId"] == model["model_id"]


def test_analyze_with_bedrock_passes_model_specific_request_fields(xzy_app):
    model = {
        "key": "claude-sonnet-5",
        "display_name": "Claude Sonnet 5",
        "model_id": "global.anthropic.claude-sonnet-5",
        "additional_model_request_fields": {"thinking": {"type": "disabled"}},
    }
    xzy_app.bedrock = Mock()
    xzy_app.bedrock.converse.return_value = {
        "output": {"message": {"content": [{"text": "analysis"}]}}
    }

    assert xzy_app.analyze_with_bedrock(model, [], []) == "analysis"
    assert xzy_app.bedrock.converse.call_args.kwargs["additionalModelRequestFields"] == {
        "thinking": {"type": "disabled"}
    }


def test_get_last_analysis_reads_exact_model_and_list_history(xzy_app):
    xzy_app.table = Mock()
    xzy_app.table.get_item.return_value = {"Item": {"analysis": "list result"}}
    model = {
        "key": "claude-haiku-4-5",
        "display_name": "Claude Haiku 4.5",
        "model_id": "haiku-id",
    }

    assert xzy_app.get_last_analysis(model, 120) == "list result"
    xzy_app.table.get_item.assert_called_once_with(
        Key={
            "p_key": xzy_app.P_KEY,
            "s_key": "latest_analysis#claude-haiku-4-5#000000000120",
        }
    )


def test_save_last_analysis_keeps_current_and_compared_list_ids(xzy_app):
    xzy_app.table = Mock()
    model = {
        "key": "claude-sonnet-4-6",
        "display_name": "Claude Sonnet 4.6",
        "model_id": "jp.anthropic.claude-sonnet-4-6",
    }

    xzy_app.save_last_analysis(model, 121, 120, "analysis")

    item = xzy_app.table.put_item.call_args.kwargs["Item"]
    assert item["s_key"] == "latest_analysis#claude-sonnet-4-6#000000000121"
    assert item["list_id"] == 121
    assert item["compared_list_id"] == 120
    assert item["analysis"] == "analysis"


def test_same_list_rerun_does_not_overwrite_previous_list_analysis(xzy_app):
    class MemoryTable:
        def __init__(self):
            self.items = {}

        def put_item(self, Item):
            self.items[(Item["p_key"], Item["s_key"])] = Item

        def get_item(self, Key):
            item = self.items.get((Key["p_key"], Key["s_key"]))
            return {"Item": item} if item else {}

    xzy_app.table = MemoryTable()
    model = {
        "key": "claude-sonnet-4-6",
        "display_name": "Claude Sonnet 4.6",
        "model_id": "jp.anthropic.claude-sonnet-4-6",
    }
    xzy_app.save_last_analysis(model, 120, 119, "last week")
    xzy_app.save_last_analysis(model, 121, 120, "current run 1")
    xzy_app.save_last_analysis(model, 121, 120, "current run 2")

    assert xzy_app.get_last_analysis(model, 120) == "last week"
    assert xzy_app.get_last_analysis(model, 121) == "current run 2"


def test_post_analysis_results_uses_one_ordered_message_per_model(xzy_app):
    response = Mock()
    results = [
        {
            "model": {"display_name": "Claude Haiku 4.5"},
            "analysis": "Haiku result",
        },
        {
            "model": {"display_name": "GPT-5.6 Luna"},
            "analysis": None,
        },
    ]

    with patch.object(xzy_app.requests, "post", return_value=response) as post:
        xzy_app.post_analysis_results_to_discord("https://example.invalid", results)

    assert post.call_count == 2
    assert post.call_args_list[0].kwargs["json"]["embeds"][0]["description"] == "**Claude Haiku 4.5**\n\nHaiku result"
    assert "解析に失敗しました" in post.call_args_list[1].kwargs["json"]["embeds"][0]["description"]


def test_lambda_posts_images_before_model_results(xzy_app):
    events = []
    current = [{"role": {"name_jp": "A"}, "on_rate": "2"}]
    previous = [{"role": {"name_jp": "B"}, "on_rate": "1"}]
    model = {"key": "test", "display_name": "Test", "model_id": "test-id"}
    results = [{"model": model, "analysis": "result"}]

    with (
        patch.dict(os.environ, {"XZY_WEBHOOK_URL": "https://example.invalid"}),
        patch.object(xzy_app, "get_last_list_id", return_value=100),
        patch.object(xzy_app, "find_latest_data", return_value=(current, 101)),
        patch.object(xzy_app, "save_last_list_id"),
        patch.object(xzy_app, "get_last_news_id", return_value=200),
        patch.object(xzy_app, "fetch_recent_patch_notes", return_value=([], 200)),
        patch.object(xzy_app, "save_last_news_id"),
        patch.object(
            xzy_app,
            "post_images_to_discord",
            side_effect=lambda *args: events.append("images"),
        ),
        patch.object(
            xzy_app,
            "fetch_ranking_data",
            return_value={"code": 0, "data": previous},
        ),
        patch.object(xzy_app, "load_analysis_models", return_value=[model]),
        patch.object(xzy_app, "analyze_with_models", return_value=results) as analyze_models,
        patch.object(xzy_app, "save_last_analysis") as save_analysis,
        patch.object(
            xzy_app,
            "post_analysis_results_to_discord",
            side_effect=lambda *args: events.append("analyses"),
        ),
    ):
        response = xzy_app.lambda_handler({}, None)

    assert response["statusCode"] == 200
    assert events == ["images", "analyses"]
    analyze_models.assert_called_once_with([model], current, previous, 100, None)
    save_analysis.assert_called_once_with(model, 101, 100, "result")


def test_fetch_ranking_data_applies_cost_overrides(xzy_app):
    api_response = {
        "code": 0,
        "data": [
            {"role_code": "18", "role": {"code": "18", "name_jp": "セラフィム", "cost": "2.0"}},
            {"role_code": "1", "role": {"code": "1", "name_jp": "other", "cost": "2.0"}},
        ],
    }
    with patch.object(xzy_app.requests, "get") as get:
        get.return_value.json.return_value = api_response
        data = xzy_app.fetch_ranking_data(188)

    assert data["data"][0]["role"]["cost"] == xzy_app.COST_OVERRIDES["18"]
    assert data["data"][1]["role"]["cost"] == "2.0"
