"""Tests for Steam news fetcher Lambda function."""

import importlib.util
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

# Load under a unique module name: every Lambda is named app.py, so a plain
# `import app` would collide with other test files in the same pytest run.
MODULE_NAME = "steam_news_batch_app"
_spec = importlib.util.spec_from_file_location(
    MODULE_NAME, Path(__file__).parent.parent / "src" / "batch" / "steam-news" / "app.py"
)
app = importlib.util.module_from_spec(_spec)
sys.modules[MODULE_NAME] = app  # Required for patch("steam_news_batch_app.xxx")
_spec.loader.exec_module(app)


class TestSteamNewsFetcher:
    """Test cases for Steam news fetcher."""

    @patch.dict(
        os.environ, {"TABLE_NAME": "test-table", "STEAM_NEWS_WEBHOOK_URL": "https://test.webhook"}
    )
    @patch("steam_news_batch_app.get_app_ids")
    @patch("steam_news_batch_app.process_app_id")
    def test_lambda_handler_success(self, mock_process, mock_get_apps):
        """Test successful execution of lambda handler."""
        mock_get_apps.return_value = [
            {
                "app_id": "2246340",
                "game_title": "Test Game 1",
                "webhook_url": "https://discord.webhook1",
            },
            {
                "app_id": "1234567",
                "game_title": "Test Game 2",
                "webhook_url": "https://discord.webhook2",
            },
        ]
        mock_process.side_effect = [2, 1]  # Return new news counts

        context = Mock()
        response = app.lambda_handler({}, context)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["app_ids_processed"] == 2
        assert body["new_news_count"] == 3
        assert mock_get_apps.call_count == 1
        assert mock_process.call_count == 2

    @patch.dict(os.environ, {"TABLE_NAME": "test-table"})
    @patch("steam_news_batch_app.get_app_ids")
    def test_lambda_handler_no_app_ids(self, mock_get_apps):
        """Test lambda handler when no app IDs are configured."""
        mock_get_apps.return_value = []

        response = app.lambda_handler({}, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert "No app IDs configured" in body["message"]

    @patch.dict(os.environ, {"TABLE_NAME": "test-table"})
    @patch("steam_news_batch_app.get_app_ids")
    def test_lambda_handler_error(self, mock_get_apps):
        """Test lambda handler error handling."""
        mock_get_apps.side_effect = Exception("Database error")

        response = app.lambda_handler({}, None)

        assert response["statusCode"] == 500
        body = json.loads(response["body"])
        assert "error" in body

    @patch("steam_news_batch_app.table")
    def test_get_app_ids_success(self, mock_table):
        """Test successful retrieval of app IDs."""
        mock_table.query.return_value = {
            "Items": [
                {
                    "p_key": "steam_news",
                    "s_key": "appid_2246340",
                    "app_id": "2246340",
                    "game_title": "モンスターハンターワイルズ",
                },
                {
                    "p_key": "steam_news",
                    "s_key": "appid_1234567",
                    "app_id": "1234567",
                    "game_title": "Test Game",
                },
            ]
        }

        app_items = app.get_app_ids()

        assert len(app_items) == 2
        assert app_items[0]["app_id"] == "2246340"
        assert app_items[0]["game_title"] == "モンスターハンターワイルズ"
        assert app_items[1]["app_id"] == "1234567"
        assert app_items[1]["game_title"] == "Test Game"

    @patch("steam_news_batch_app.table")
    def test_get_app_ids_empty(self, mock_table):
        """Test get_app_ids when no app IDs exist."""
        mock_table.query.return_value = {"Items": []}

        app_items = app.get_app_ids()

        assert len(app_items) == 0

    @patch("steam_news_batch_app.feedparser.parse")
    @patch("steam_news_batch_app.batch_check_news_exists")
    @patch("steam_news_batch_app.save_news")
    @patch("steam_news_batch_app.post_to_discord")
    def test_process_app_id_success(self, mock_discord, mock_save, mock_batch_check, mock_parse):
        """Test successful processing of app ID."""
        # Mock RSS feed
        mock_entry1 = {
            "id": "https://store.steampowered.com/news/app/2246340/view/123",
            "title": "News 1",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Description 1",
            "published": "2025-01-01T00:00:00Z",
        }
        mock_entry2 = {
            "id": "https://store.steampowered.com/news/app/2246340/view/456",
            "title": "News 2",
            "link": "https://store.steampowered.com/news/app/2246340/view/456",
            "description": "Description 2",
            "published": "2025-01-02T00:00:00Z",
        }

        mock_feed = Mock()
        mock_feed.entries = [mock_entry1, mock_entry2]
        mock_parse.return_value = mock_feed

        # First news exists, second is new
        mock_batch_check.return_value = {mock_entry1["id"]}

        new_count = app.process_app_id("2246340", "Test Game", "https://discord.webhook")

        assert new_count == 1
        assert mock_save.call_count == 1
        assert mock_discord.call_count == 1
        # Verify batch_check_news_exists was called with correct args
        mock_batch_check.assert_called_once_with("2246340", [mock_entry1["id"], mock_entry2["id"]])
        # Verify game_title and webhook_url were passed to post_to_discord
        mock_discord.assert_called_once()
        call_args = mock_discord.call_args[0]
        assert call_args[1] == "Test Game"
        assert call_args[3] == "https://discord.webhook"

    @patch("steam_news_batch_app.feedparser.parse")
    def test_process_app_id_empty_feed(self, mock_parse):
        """Test processing app ID with empty feed."""
        mock_feed = Mock()
        mock_feed.entries = []
        mock_parse.return_value = mock_feed

        new_count = app.process_app_id("2246340", "Test Game")

        assert new_count == 0

    @patch("steam_news_batch_app.feedparser.parse")
    @patch("steam_news_batch_app.batch_check_news_exists")
    def test_process_app_id_all_existing(self, mock_batch_check, mock_parse):
        """Test processing app ID when all news already exist."""
        mock_entry = {
            "id": "https://store.steampowered.com/news/app/2246340/view/123",
            "title": "News 1",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Description 1",
            "published": "2025-01-01T00:00:00Z",
        }

        mock_feed = Mock()
        mock_feed.entries = [mock_entry]
        mock_parse.return_value = mock_feed

        # All news already exist
        mock_batch_check.return_value = {mock_entry["id"]}

        new_count = app.process_app_id("2246340", "Test Game")

        assert new_count == 0

    @patch("steam_news_batch_app.feedparser.parse")
    @patch("steam_news_batch_app.batch_check_news_exists")
    @patch("steam_news_batch_app.save_news")
    @patch("steam_news_batch_app.post_to_discord")
    def test_process_app_id_multiple_new_only_posts_latest(
        self, mock_discord, mock_save, mock_batch_check, mock_parse
    ):
        """Test that only the latest new news item is posted to Discord."""
        now = datetime.now(tz=UTC)
        older_time = time.gmtime((now - timedelta(days=1)).timestamp())
        newer_time = time.gmtime(now.timestamp())

        mock_entry_older = {
            "id": "https://store.steampowered.com/news/app/2246340/view/111",
            "title": "Older News",
            "link": "https://store.steampowered.com/news/app/2246340/view/111",
            "description": "Older",
            "published": "older",
            "published_parsed": older_time,
        }
        mock_entry_newer = {
            "id": "https://store.steampowered.com/news/app/2246340/view/222",
            "title": "Newer News",
            "link": "https://store.steampowered.com/news/app/2246340/view/222",
            "description": "Newer",
            "published": "newer",
            "published_parsed": newer_time,
        }

        mock_feed = Mock()
        mock_feed.entries = [mock_entry_older, mock_entry_newer]
        mock_parse.return_value = mock_feed

        # Both entries are new
        mock_batch_check.return_value = set()

        new_count = app.process_app_id("2246340", "Test Game", "https://discord.webhook")

        assert new_count == 2
        # Both new entries are saved to DynamoDB
        assert mock_save.call_count == 2
        # Only the latest entry is posted to Discord
        mock_discord.assert_called_once()
        call_args = mock_discord.call_args[0]
        assert call_args[2] == mock_entry_newer

    @patch("steam_news_batch_app.feedparser.parse")
    @patch("steam_news_batch_app.batch_check_news_exists")
    @patch("steam_news_batch_app.save_news")
    @patch("steam_news_batch_app.post_to_discord")
    def test_process_app_id_skips_discord_for_old_news(
        self, mock_discord, mock_save, mock_batch_check, mock_parse
    ):
        """Test that news older than NEWS_MAX_AGE_DAYS is not posted to Discord."""
        old_time = time.gmtime(
            (datetime.now(tz=UTC) - timedelta(days=app.NEWS_MAX_AGE_DAYS + 1)).timestamp()
        )

        mock_entry = {
            "id": "https://store.steampowered.com/news/app/2246340/view/123",
            "title": "Old News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Old",
            "published": "old",
            "published_parsed": old_time,
        }

        mock_feed = Mock()
        mock_feed.entries = [mock_entry]
        mock_parse.return_value = mock_feed

        mock_batch_check.return_value = set()

        new_count = app.process_app_id("2246340", "Test Game", "https://discord.webhook")

        assert new_count == 1
        assert mock_save.call_count == 1
        mock_discord.assert_not_called()

    def test_get_entry_timestamp_missing(self):
        """Test get_entry_timestamp when published_parsed is missing."""
        assert app.get_entry_timestamp({}) == 0

    def test_is_recent_missing_date_defaults_true(self):
        """Test is_recent defaults to True when no published date is available."""
        assert app.is_recent({}) is True

    def test_is_recent_within_max_age(self):
        """Test is_recent returns True for a recent entry."""
        recent_time = time.gmtime(datetime.now(tz=UTC).timestamp())
        assert app.is_recent({"published_parsed": recent_time}) is True

    def test_is_recent_older_than_max_age(self):
        """Test is_recent returns False for an entry older than NEWS_MAX_AGE_DAYS."""
        old_time = time.gmtime(
            (datetime.now(tz=UTC) - timedelta(days=app.NEWS_MAX_AGE_DAYS + 1)).timestamp()
        )
        assert app.is_recent({"published_parsed": old_time}) is False

    @patch("steam_news_batch_app.dynamodb")
    def test_batch_check_news_exists(self, mock_dynamodb):
        """Test batch checking news existence."""
        # Mock batch_get_item response
        mock_dynamodb.batch_get_item.return_value = {
            "Responses": {
                "aki-utils-dev": [
                    {"p_key": "steam_news", "s_key": "news_2246340_123"},
                    {"p_key": "steam_news", "s_key": "news_2246340_456"},
                ]
            },
            "UnprocessedKeys": {},
        }

        guids = [
            "https://store.steampowered.com/news/app/2246340/view/123",
            "https://store.steampowered.com/news/app/2246340/view/456",
            "https://store.steampowered.com/news/app/2246340/view/789",
        ]

        existing_guids = app.batch_check_news_exists("2246340", guids)

        assert len(existing_guids) == 2
        assert "https://store.steampowered.com/news/app/2246340/view/123" in existing_guids
        assert "https://store.steampowered.com/news/app/2246340/view/456" in existing_guids
        assert "https://store.steampowered.com/news/app/2246340/view/789" not in existing_guids

    @patch("steam_news_batch_app.dynamodb")
    def test_batch_check_news_exists_empty(self, mock_dynamodb):
        """Test batch checking with empty list."""
        existing_guids = app.batch_check_news_exists("2246340", [])

        assert len(existing_guids) == 0
        mock_dynamodb.batch_get_item.assert_not_called()

    @patch("steam_news_batch_app.dynamodb")
    def test_batch_check_news_exists_with_unprocessed_keys(self, mock_dynamodb):
        """Test batch checking handles unprocessed keys."""
        # First call returns some results with unprocessed keys
        # Second call (retry) returns the remaining results
        mock_dynamodb.batch_get_item.side_effect = [
            {
                "Responses": {
                    "aki-utils-dev": [
                        {"p_key": "steam_news", "s_key": "news_2246340_123"},
                    ]
                },
                "UnprocessedKeys": {
                    "aki-utils-dev": {
                        "Keys": [{"p_key": "steam_news", "s_key": "news_2246340_456"}]
                    }
                },
            },
            {
                "Responses": {
                    "aki-utils-dev": [
                        {"p_key": "steam_news", "s_key": "news_2246340_456"},
                    ]
                },
                "UnprocessedKeys": {},
            },
        ]

        guids = [
            "https://store.steampowered.com/news/app/2246340/view/123",
            "https://store.steampowered.com/news/app/2246340/view/456",
        ]

        existing_guids = app.batch_check_news_exists("2246340", guids)

        assert len(existing_guids) == 2
        assert mock_dynamodb.batch_get_item.call_count == 2

    @patch("steam_news_batch_app.table")
    @patch("steam_news_batch_app.datetime")
    def test_save_news_success(self, mock_datetime, mock_table):
        """Test successful saving of news to DynamoDB."""
        mock_now = datetime(2025, 1, 1, 0, 0, 0)
        mock_datetime.now.return_value = mock_now

        entry = {
            "id": "https://store.steampowered.com/news/app/2246340/view/123",
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Test Description",
            "published": "2025-01-01T00:00:00Z",
        }

        app.save_news("2246340", entry)

        mock_table.put_item.assert_called_once()
        call_args = mock_table.put_item.call_args
        item = call_args[1]["Item"]

        assert item["p_key"] == "steam_news"
        assert item["s_key"].startswith("news_2246340_")
        assert item["app_id"] == "2246340"
        assert item["title"] == "Test News"
        assert item["link"] == entry["link"]
        assert item["description"] == "Test Description"

    @patch("steam_news_batch_app.table")
    @patch("steam_news_batch_app.datetime")
    def test_save_news_strips_html_tags(self, mock_datetime, mock_table):
        """Test that HTML tags are stripped when saving to DynamoDB."""
        mock_now = datetime(2025, 1, 1, 0, 0, 0)
        mock_datetime.now.return_value = mock_now

        entry = {
            "id": "https://store.steampowered.com/news/app/2246340/view/123",
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "<b>Test</b> <div>HTML</div> &lt;tags&gt;",
            "published": "2025-01-01T00:00:00Z",
        }

        app.save_news("2246340", entry)

        mock_table.put_item.assert_called_once()
        call_args = mock_table.put_item.call_args
        item = call_args[1]["Item"]

        # Verify HTML tags are stripped
        assert "<b>" not in item["description"]
        assert "<div>" not in item["description"]
        assert item["description"] == "Test HTML <tags>"

    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_success(self, mock_post):
        """Test successful posting to Discord."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_post.return_value = mock_response

        entry = {
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Test Description",
            "published": "2025-01-01T00:00:00Z",
        }

        app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        mock_post.assert_called_once()
        call_args = mock_post.call_args
        payload = call_args[1]["json"]

        assert "embeds" in payload
        assert len(payload["embeds"]) == 1
        assert payload["embeds"][0]["title"] == "Test News"
        assert payload["embeds"][0]["url"] == entry["link"]
        assert "timestamp" not in payload["embeds"][0]  # timestamp should not be included
        assert payload["embeds"][0]["author"]["name"] == "Test Game"
        assert "2246340" in payload["embeds"][0]["footer"]["text"]

    def test_needs_translation(self):
        """English news needs translation, Japanese news does not."""
        assert app.needs_translation("Patch Notes v1.2", "Fixed several bugs.") is True
        assert app.needs_translation("アップデートのお知らせ", "不具合を修正しました") is False
        assert app.needs_translation("Patch v1.2", "バグを修正しました") is False
        assert app.needs_translation("1.2.0", "") is False

    @patch("steam_news_batch_app.bedrock")
    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_translates_english(self, mock_post, mock_bedrock):
        """English news is translated and marked as AI-translated."""
        mock_post.return_value = Mock(raise_for_status=Mock())
        mock_bedrock.converse.return_value = {
            "output": {
                "message": {
                    "content": [
                        {"text": '```json\n{"title": "パッチノート", "description": "不具合を修正"}\n```'}
                    ]
                }
            }
        }
        entry = {"title": "Patch Notes", "link": "https://x", "description": "Fixed bugs."}

        with patch.object(app, "translation_enabled", True):
            app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "パッチノート"
        assert embed["description"].startswith(app.TRANSLATION_NOTICE)
        assert embed["description"].endswith("不具合を修正")
        assert "AI翻訳" in embed["footer"]["text"]
        assert mock_bedrock.converse.call_args[1]["modelId"] == app.translation_model_id

    @patch("steam_news_batch_app.bedrock")
    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_translation_failure_posts_original(self, mock_post, mock_bedrock):
        """Translation failure falls back to the original text."""
        mock_post.return_value = Mock(raise_for_status=Mock())
        mock_bedrock.converse.side_effect = Exception("throttled")
        entry = {"title": "Patch Notes", "link": "https://x", "description": "Fixed bugs."}

        with patch.object(app, "translation_enabled", True):
            app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        embed = mock_post.call_args[1]["json"]["embeds"][0]
        assert embed["title"] == "Patch Notes"
        assert embed["description"] == "Fixed bugs."
        assert "AI翻訳" not in embed["footer"]["text"]

    @patch("steam_news_batch_app.bedrock")
    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_japanese_not_translated(self, mock_post, mock_bedrock):
        """Japanese news is posted as-is without calling Bedrock."""
        mock_post.return_value = Mock(raise_for_status=Mock())
        entry = {"title": "お知らせ", "link": "https://x", "description": "メンテナンスです"}

        with patch.object(app, "translation_enabled", True):
            app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        mock_bedrock.converse.assert_not_called()
        assert mock_post.call_args[1]["json"]["embeds"][0]["title"] == "お知らせ"

    def test_post_to_discord_no_webhook(self):
        """Test posting to Discord when webhook URL is not configured."""
        entry = {
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Test Description",
            "published": "2025-01-01T00:00:00Z",
        }

        # Should not raise exception
        app.post_to_discord("2246340", "Test Game", entry, None)

    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_long_description(self, mock_post):
        """Test posting to Discord with long description."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_post.return_value = mock_response

        long_description = "x" * 600
        entry = {
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": long_description,
            "published": "2025-01-01T00:00:00Z",
        }

        app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        call_args = mock_post.call_args
        payload = call_args[1]["json"]
        posted_description = payload["embeds"][0]["description"]

        assert len(posted_description) <= 500
        assert posted_description.endswith("...")

    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_long_title(self, mock_post):
        """Test posting to Discord with long title."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_post.return_value = mock_response

        long_title = "x" * 300
        entry = {
            "title": long_title,
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": "Test Description",
            "published": "2025-01-01T00:00:00Z",
        }

        app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        call_args = mock_post.call_args
        payload = call_args[1]["json"]
        posted_title = payload["embeds"][0]["title"]

        assert len(posted_title) <= 256
        assert posted_title.endswith("...")


class TestHTMLStripping:
    """Test cases for HTML tag stripping."""

    def test_strip_html_tags_simple(self):
        """Test stripping simple HTML tags."""
        text = "<div>Hello World</div>"
        result = app.strip_html_tags(text)
        assert result == "Hello World"

    def test_strip_html_tags_complex(self):
        """Test stripping complex HTML with multiple tags."""
        text = '<div class="bb_h3"><b>Test Title</b></div> <br /><p>Content here</p>'
        result = app.strip_html_tags(text)
        assert result == "Test Title Content here"

    def test_strip_html_tags_with_entities(self):
        """Test stripping HTML and unescaping entities."""
        text = "<p>Test &lt;tag&gt; and &amp; symbol</p>"
        result = app.strip_html_tags(text)
        assert result == "Test <tag> and & symbol"

    def test_strip_html_tags_with_whitespace(self):
        """Test stripping HTML and normalizing whitespace."""
        text = "<div>  Multiple   \n  spaces  </div>"
        result = app.strip_html_tags(text)
        assert result == "Multiple spaces"

    def test_strip_html_tags_real_example(self):
        """Test stripping HTML from real RSS example."""
        text = (
            '<div class="bb_h3"><b>以下の不具合を解消する修正パッチVer.1.030.02.00を配信いたしました。'
            "<br />お客様にご不便、ご迷惑をお掛けしましたこと、お詫び申し上げます。</b></div>"
            "<br /><hr /><br />Steam®版において、以下の不具合が発生していることを確認しており、"
            "現在修正中です。"
        )
        result = app.strip_html_tags(text)
        assert "<" not in result
        assert ">" not in result
        assert "以下の不具合を解消する修正パッチVer.1.030.02.00を配信いたしました。" in result

    def test_strip_html_tags_empty(self):
        """Test stripping from empty string."""
        text = ""
        result = app.strip_html_tags(text)
        assert result == ""

    @patch("steam_news_batch_app.requests.post")
    def test_post_to_discord_with_html_tags(self, mock_post):
        """Test posting to Discord with HTML tags in description."""
        mock_response = Mock()
        mock_response.raise_for_status = Mock()
        mock_post.return_value = mock_response

        entry = {
            "title": "Test News",
            "link": "https://store.steampowered.com/news/app/2246340/view/123",
            "description": '<div class="bb_h3"><b>Test</b></div><p>Content with &lt;tags&gt;</p>',
            "published": "2025-01-01T00:00:00Z",
        }

        app.post_to_discord("2246340", "Test Game", entry, "https://test.webhook")

        call_args = mock_post.call_args
        payload = call_args[1]["json"]
        posted_description = payload["embeds"][0]["description"]

        # HTML tags should be removed
        assert "<div" not in posted_description
        assert "<b>" not in posted_description
        assert "<p>" not in posted_description
        # Content should remain
        assert "Test" in posted_description
        assert "Content with <tags>" in posted_description
