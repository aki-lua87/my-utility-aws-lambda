"""Tests for Steam news API Lambda function."""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

# Load under a unique module name: every Lambda is named app.py, so a plain
# `import app` would collide with other test files in the same pytest run.
MODULE_NAME = "steam_news_api_app"
_spec = importlib.util.spec_from_file_location(
    MODULE_NAME, Path(__file__).parent.parent / "src" / "web_api" / "steam-news" / "app.py"
)
app = importlib.util.module_from_spec(_spec)
sys.modules[MODULE_NAME] = app  # Required for patch("steam_news_api_app.xxx")
_spec.loader.exec_module(app)


class TestSteamNewsApi:
    """Test cases for Steam news API."""

    @patch("steam_news_api_app.table")
    def test_register_app_id_success_with_title(self, mock_table):
        """Test successful app ID registration with game title provided."""
        event = {
            "httpMethod": "POST",
            "path": "/steam-news/appid",
            "body": json.dumps({"app_id": "2246340", "game_title": "モンスターハンターワイルズ"}),
        }

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["app_id"] == "2246340"
        assert body["game_title"] == "モンスターハンターワイルズ"
        mock_table.put_item.assert_called_once()

    @patch("steam_news_api_app.get_game_title_from_steam")
    @patch("steam_news_api_app.table")
    def test_register_app_id_success_auto_fetch(self, mock_table, mock_get_title):
        """Test successful app ID registration with auto-fetched game title."""
        mock_get_title.return_value = "モンスターハンターワイルズ"

        event = {
            "httpMethod": "POST",
            "path": "/steam-news/appid",
            "body": json.dumps({"app_id": "2246340"}),
        }

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["app_id"] == "2246340"
        assert body["game_title"] == "モンスターハンターワイルズ"
        mock_get_title.assert_called_once_with("2246340")
        mock_table.put_item.assert_called_once()

    @patch("steam_news_api_app.get_game_title_from_steam")
    @patch("steam_news_api_app.table")
    def test_register_app_id_not_found_in_steam(self, mock_table, mock_get_title):
        """Test registration when app ID not found in Steam Store."""
        mock_get_title.return_value = None

        event = {
            "httpMethod": "POST",
            "path": "/steam-news/appid",
            "body": json.dumps({"app_id": "9999999"}),
        }

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 404
        body = json.loads(response["body"])
        assert "Failed to retrieve game title for App ID 9999999" in body["error"]
        mock_table.put_item.assert_not_called()

    @patch("steam_news_api_app.table")
    def test_register_app_id_missing_app_id(self, mock_table):
        """Test registration with missing app_id."""
        event = {
            "httpMethod": "POST",
            "path": "/steam-news/appid",
            "body": json.dumps({"game_title": "Test Game"}),
        }

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "app_id is required" in body["error"]

    @patch("steam_news_api_app.table")
    def test_register_app_id_invalid_app_id(self, mock_table):
        """Test registration with non-numeric app_id."""
        event = {
            "httpMethod": "POST",
            "path": "/steam-news/appid",
            "body": json.dumps({"app_id": "abc123", "game_title": "Test Game"}),
        }

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "must be numeric" in body["error"]

    @patch("steam_news_api_app.table")
    def test_register_app_id_invalid_json(self, mock_table):
        """Test registration with invalid JSON."""
        event = {"httpMethod": "POST", "path": "/steam-news/appid", "body": "invalid json"}

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "Invalid JSON" in body["error"]

    @patch("steam_news_api_app.table")
    def test_list_app_ids_success(self, mock_table):
        """Test successful listing of app IDs."""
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

        event = {"httpMethod": "GET", "path": "/steam-news/appids"}

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["app_ids"]) == 2
        assert body["app_ids"][0]["app_id"] == "2246340"
        assert body["app_ids"][1]["game_title"] == "Test Game"

    @patch("steam_news_api_app.table")
    def test_list_app_ids_empty(self, mock_table):
        """Test listing when no app IDs exist."""
        mock_table.query.return_value = {"Items": []}

        event = {"httpMethod": "GET", "path": "/steam-news/appids"}

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["app_ids"]) == 0

    def test_invalid_route(self):
        """Test request to invalid route."""
        event = {"httpMethod": "GET", "path": "/invalid/route"}

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 404
        body = json.loads(response["body"])
        assert "Not found" in body["error"]

    @patch("steam_news_api_app.table")
    def test_lambda_handler_exception(self, mock_table):
        """Test lambda handler error handling."""
        mock_table.query.side_effect = Exception("Database error")

        event = {"httpMethod": "GET", "path": "/steam-news/appids"}

        response = app.lambda_handler(event, None)

        assert response["statusCode"] == 500
        body = json.loads(response["body"])
        assert "error" in body


class TestGetGameTitleFromSteam:
    """Test cases for get_game_title_from_steam function."""

    @patch("steam_news_api_app.requests.get")
    def test_get_game_title_success(self, mock_get):
        """Test successful retrieval of game title."""
        mock_response = Mock()
        mock_response.json.return_value = {
            "2246340": {
                "success": True,
                "data": {"name": "モンスターハンターワイルズ"},
            }
        }
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        title = app.get_game_title_from_steam("2246340")

        assert title == "モンスターハンターワイルズ"
        mock_get.assert_called_once()

    @patch("steam_news_api_app.requests.get")
    def test_get_game_title_not_found(self, mock_get):
        """Test when app ID not found."""
        mock_response = Mock()
        mock_response.json.return_value = {"9999999": {"success": False}}
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        title = app.get_game_title_from_steam("9999999")

        assert title is None

    @patch("steam_news_api_app.requests.get")
    def test_get_game_title_api_error(self, mock_get):
        """Test when API request fails."""
        mock_get.side_effect = Exception("API Error")

        title = app.get_game_title_from_steam("2246340")

        assert title is None


class TestRegisterAppId:
    """Test cases for register_app_id function."""

    @patch("steam_news_api_app.table")
    def test_register_updates_existing(self, mock_table):
        """Test that registration updates existing app ID."""
        event = {"body": json.dumps({"app_id": "2246340", "game_title": "Updated Title"})}

        response = app.register_app_id(event)

        assert response["statusCode"] == 200
        call_args = mock_table.put_item.call_args
        item = call_args[1]["Item"]
        assert item["game_title"] == "Updated Title"

    @patch("steam_news_api_app.table")
    def test_register_with_webhook_url(self, mock_table):
        """Test registration with webhook URL."""
        event = {
            "body": json.dumps(
                {
                    "app_id": "2246340",
                    "game_title": "Test Game",
                    "webhook_url": "https://discord.com/api/webhooks/123",
                }
            )
        }

        response = app.register_app_id(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["webhook_url"] == "https://discord.com/api/webhooks/123"

        # Verify webhook_url was saved to DB
        call_args = mock_table.put_item.call_args
        item = call_args[1]["Item"]
        assert item["webhook_url"] == "https://discord.com/api/webhooks/123"

    @patch("steam_news_api_app.table")
    def test_register_without_webhook_url(self, mock_table):
        """Test registration without webhook URL (should not include it)."""
        event = {"body": json.dumps({"app_id": "2246340", "game_title": "Test Game"})}

        response = app.register_app_id(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert "webhook_url" not in body

        # Verify webhook_url was not saved to DB
        call_args = mock_table.put_item.call_args
        item = call_args[1]["Item"]
        assert "webhook_url" not in item


class TestListAppIds:
    """Test cases for list_app_ids function."""

    @patch("steam_news_api_app.table")
    def test_list_handles_missing_game_title(self, mock_table):
        """Test listing handles items without game_title."""
        mock_table.query.return_value = {
            "Items": [
                {
                    "p_key": "steam_news",
                    "s_key": "appid_2246340",
                    "app_id": "2246340",
                    # Missing game_title
                },
            ]
        }

        event = {}
        response = app.list_app_ids(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["app_ids"][0]["game_title"] is None

    @patch("steam_news_api_app.table")
    def test_list_excludes_webhook_url(self, mock_table):
        """Test listing never exposes webhook_url (it is a secret)."""
        mock_table.query.return_value = {
            "Items": [
                {
                    "p_key": "steam_news",
                    "s_key": "appid_2246340",
                    "app_id": "2246340",
                    "game_title": "Test Game",
                    "webhook_url": "https://discord.com/api/webhooks/123",
                },
                {
                    "p_key": "steam_news",
                    "s_key": "appid_1234567",
                    "app_id": "1234567",
                    "game_title": "Game Without Webhook",
                    # No webhook_url
                },
            ]
        }

        event = {}
        response = app.list_app_ids(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["app_ids"]) == 2
        assert all("webhook_url" not in item for item in body["app_ids"])
        assert "discord.com/api/webhooks" not in response["body"]


class TestGetNews:
    """Test cases for get_news function."""

    @patch("steam_news_api_app.table")
    def test_get_news_with_app_ids(self, mock_table):
        """Test getting news with specific app IDs."""
        # Mock get_item for game title
        mock_table.get_item.return_value = {
            "Item": {
                "p_key": "steam_news",
                "s_key": "appid_2246340",
                "app_id": "2246340",
                "game_title": "Test Game",
            }
        }

        # Mock query for news
        mock_table.query.return_value = {
            "Items": [
                {
                    "p_key": "steam_news",
                    "s_key": "news_2246340_123",
                    "app_id": "2246340",
                    "news_id": "123",
                    "title": "News 1",
                    "link": "https://example.com/1",
                    "description": "Description 1",
                    "pub_date": "Thu, 30 Oct 2025 02:06:11 +0000",
                    "created_at": "2025-10-30T02:06:11Z",
                },
                {
                    "p_key": "steam_news",
                    "s_key": "news_2246340_456",
                    "app_id": "2246340",
                    "news_id": "456",
                    "title": "News 2",
                    "link": "https://example.com/2",
                    "description": "Description 2",
                    "pub_date": "Wed, 29 Oct 2025 02:06:11 +0000",
                    "created_at": "2025-10-29T02:06:11Z",
                },
            ]
        }

        event = {
            "queryStringParameters": {
                "app_ids": "2246340",
                "limit": "10",
            }
        }

        response = app.get_news(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["news"]) == 2
        assert body["total"] == 2
        # Check sorted by newest first
        assert body["news"][0]["title"] == "News 1"
        # Check game_title is included
        assert body["news"][0]["game_title"] == "Test Game"
        # Check unwanted fields are not included
        assert "app_id" not in body["news"][0]
        assert "news_id" not in body["news"][0]
        assert "created_at" not in body["news"][0]

    @patch("steam_news_api_app.table")
    def test_get_news_with_limit(self, mock_table):
        """Test getting news with limit."""
        # Mock get_item for game title
        mock_table.get_item.return_value = {
            "Item": {
                "p_key": "steam_news",
                "s_key": "appid_2246340",
                "app_id": "2246340",
                "game_title": "Test Game",
            }
        }

        # Mock query for news
        mock_table.query.return_value = {
            "Items": [
                {
                    "p_key": "steam_news",
                    "s_key": f"news_2246340_{i}",
                    "app_id": "2246340",
                    "news_id": str(i),
                    "title": f"News {i}",
                    "link": f"https://example.com/{i}",
                    "description": f"Description {i}",
                    "pub_date": f"Thu, {30 - i} Oct 2025 02:06:11 +0000",
                    "created_at": f"2025-10-{30 - i}T02:06:11Z",
                }
                for i in range(20)
            ]
        }

        event = {
            "queryStringParameters": {
                "app_ids": "2246340",
                "limit": "5",
            }
        }

        response = app.get_news(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["news"]) == 5
        assert body["total"] == 20
        # Check game_title is included
        assert body["news"][0]["game_title"] == "Test Game"

    @patch("steam_news_api_app.table")
    def test_get_news_without_app_ids(self, mock_table):
        """Test getting news for all registered app IDs."""

        # Mock two queries: first for app IDs, second for news
        def query_side_effect(*args, **kwargs):
            key_condition = kwargs.get("KeyConditionExpression")
            # Check if querying for app IDs or news
            if "appid_" in str(key_condition):
                return {
                    "Items": [
                        {"p_key": "steam_news", "s_key": "appid_2246340", "app_id": "2246340"}
                    ]
                }
            else:
                return {
                    "Items": [
                        {
                            "p_key": "steam_news",
                            "s_key": "news_2246340_123",
                            "app_id": "2246340",
                            "news_id": "123",
                            "title": "News 1",
                            "link": "https://example.com/1",
                            "description": "Description 1",
                            "pub_date": "Thu, 30 Oct 2025 02:06:11 +0000",
                            "created_at": "2025-10-30T02:06:11Z",
                        }
                    ]
                }

        mock_table.query.side_effect = query_side_effect

        # Mock get_item for game title
        mock_table.get_item.return_value = {
            "Item": {
                "p_key": "steam_news",
                "s_key": "appid_2246340",
                "app_id": "2246340",
                "game_title": "Test Game",
            }
        }

        event = {"queryStringParameters": {"limit": "10"}}

        response = app.get_news(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["news"]) == 1

    @patch("steam_news_api_app.table")
    def test_get_news_invalid_limit(self, mock_table):
        """Test getting news with invalid limit."""
        event = {
            "queryStringParameters": {
                "app_ids": "2246340",
                "limit": "0",
            }
        }

        response = app.get_news(event)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "limit must be between" in body["error"]

    @patch("steam_news_api_app.table")
    def test_get_news_no_results(self, mock_table):
        """Test getting news with no results."""
        mock_table.query.return_value = {"Items": []}

        event = {
            "queryStringParameters": {
                "app_ids": "9999999",
                "limit": "10",
            }
        }

        response = app.get_news(event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert len(body["news"]) == 0
        assert body["total"] == 0
