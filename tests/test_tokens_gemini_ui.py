from __future__ import annotations

import base64
import json
import os
import threading
import time
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest

import gemini_helper
import tokens
from conftest import RecordingIOBridge
from ui_bridge import IOBridge


class TestUIBridge:
    def test_base_iobridge_defaults(self):
        bridge = IOBridge()
        assert bridge.log("ignored") is None
        assert bridge.prompt_text("Enter name", default="fallback", options=["a", "b"]) == "fallback"
        assert bridge.prompt_choice("Choose", ["First", "Second"]) == "First"
        assert bridge.prompt_choice("Choose empty", []) is None

    def test_open_url_uses_webbrowser_then_windows_startfile_then_prints(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        bridge = IOBridge()
        opened = []
        monkeypatch.setattr("ui_bridge.webbrowser.open", lambda url, new=0, autoraise=True: opened.append((url, new, autoraise)))
        bridge.open_url("https://www.ebay.co.uk/itm/123")
        assert opened == [("https://www.ebay.co.uk/itm/123", 2, False)]

        # When webbrowser.open raises on Windows, fall back to os.startfile
        started = []
        monkeypatch.setattr("ui_bridge.webbrowser.open", Mock(side_effect=RuntimeError("no browser")))
        monkeypatch.setattr("ui_bridge.sys.platform", "win32")
        monkeypatch.setattr("ui_bridge.os.startfile", lambda u: started.append(u), raising=False)
        bridge.open_url("https://www.amazon.co.uk/dp/B01")
        assert started == ["https://www.amazon.co.uk/dp/B01"]

        # When both fail, print fallback message without raising
        monkeypatch.setattr("ui_bridge.os.startfile", Mock(side_effect=OSError("fail")), raising=False)
        bridge.open_url("https://www.amazon.co.uk/dp/B02")
        assert "Failed to open URL: https://www.amazon.co.uk/dp/B02" in capsys.readouterr().out


class TestTokensModule:
    def test_save_load_and_clear_user_token(self, tmp_path: Path):
        io = RecordingIOBridge()
        assert tokens.load_tokens() == {}
        assert tokens.clear_user_token(io) is True
        assert any("No token file found" in m for m in io.logs)

        # Corrupt JSON file returns {}
        Path(tokens.TOKENS_FILE).write_text("{corrupt", encoding="utf-8")
        assert tokens.load_tokens() == {}

        # Save both tokens, then clear user_token while keeping application_token
        payload = {
            "application_token": {"access_token": "app-1"},
            "user_token": {"access_token": "user-1"},
        }
        tokens.save_tokens(payload, io)
        assert tokens.load_tokens() == payload

        assert tokens.clear_user_token(io) is True
        remaining = tokens.load_tokens()
        assert remaining == {"application_token": {"access_token": "app-1"}}

    def test_oauth_callback_code_memory_and_file_handoff_and_permission_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        tokens.set_oauth_callback_code("auth-code-123")
        with tokens._OAUTH_CODE_LOCK:
            assert tokens._poll_oauth_code() == "auth-code-123"
            assert tokens._poll_oauth_code() is None

        # Simulate file-only handoff with secure mode 0o600
        code_file = Path(tokens._oauth_code_file_path())
        code_file.write_text("file-code-456\n", encoding="utf-8")
        real_stat = os.stat

        def secure_stat(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            if Path(p) == code_file:
                return SimpleNamespace(st_mode=0o100600)
            return st

        monkeypatch.setattr(tokens.os, "stat", secure_stat)
        with tokens._OAUTH_CODE_LOCK:
            assert tokens._poll_oauth_code() == "file-code-456"
        assert not code_file.exists()

        # Simulate insecure file permissions (group/world readable 0o644) -> rejected and deleted
        code_file.write_text("insecure-code", encoding="utf-8")

        def insecure_stat(p, *args, **kwargs):
            st = real_stat(p, *args, **kwargs)
            if Path(p) == code_file:
                return SimpleNamespace(st_mode=0o100644)
            return st

        monkeypatch.setattr(tokens.os, "stat", insecure_stat)
        with tokens._OAUTH_CODE_LOCK:
            assert tokens._poll_oauth_code() is None
        assert not code_file.exists()

    def test_get_application_token_reuse_request_missing_creds_and_error(
        self, make_http_response, tmp_path: Path
    ):
        io = RecordingIOBridge()
        now = time.time()

        # Valid cached token is reused without network call
        valid_existing = {
            "application_token": {
                "access_token": "cached-app",
                "timestamp": now,
                "expires_in": 7200,
            }
        }
        assert tokens.get_application_token(valid_existing, io)["access_token"] == "cached-app"

        # Near-expiry token requests a fresh token with Basic auth
        expired_existing = {
            "application_token": {
                "access_token": "stale-app",
                "timestamp": now - 7000,
                "expires_in": 7200,
            }
        }
        resp = make_http_response(json_data={"access_token": "fresh-app", "expires_in": 7200})
        with patch("tokens.requests.post", return_value=resp) as mock_post:
            fresh = tokens.get_application_token(expired_existing, io)

        assert fresh["access_token"] == "fresh-app"
        assert "timestamp" in fresh
        expected_b64 = base64.b64encode(b"test-app-id:test-cert-id").decode()
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == f"Basic {expected_b64}"
        assert mock_post.call_args.kwargs["data"]["grant_type"] == "client_credentials"

        # HTTP error returns None
        with patch(
            "tokens.requests.post",
            return_value=make_http_response(status_code=401, raise_http_error=True),
        ):
            assert tokens.get_application_token({}, io) is None

        # Missing credentials in .env returns None immediately
        Path(tokens._ENV_PATH).write_text("EBAY_CLIENT_ID=\nEBAY_CLIENT_SECRET=\n", encoding="utf-8")
        assert tokens.get_application_token({}, io) is None

    def test_refresh_and_full_user_token_flows(
        self, make_http_response, monkeypatch: pytest.MonkeyPatch
    ):
        io = RecordingIOBridge()

        # refresh_user_token preserves refresh_token if eBay omits it
        refresh_resp = make_http_response(
            json_data={"access_token": "refreshed-user-tok", "expires_in": 7200}
        )
        with patch("tokens.requests.post", return_value=refresh_resp):
            refreshed = tokens.refresh_user_token("orig-refresh-tok", io)
        assert refreshed["access_token"] == "refreshed-user-tok"
        assert refreshed["refresh_token"] == "orig-refresh-tok"

        # get_ebay_user_token uses cached token when still valid
        valid_user = {
            "user_token": {
                "access_token": "still-valid-user",
                "timestamp": time.time(),
                "expires_in": 7200,
            }
        }
        assert tokens.get_ebay_user_token(valid_user, io)["access_token"] == "still-valid-user"

        # Expired user token with refresh_token refreshes automatically
        expired_user = {
            "user_token": {
                "access_token": "expired",
                "refresh_token": "r-tok",
                "timestamp": time.time() - 9000,
                "expires_in": 7200,
            }
        }
        with patch("tokens.requests.post", return_value=refresh_resp):
            got = tokens.get_ebay_user_token(expired_user, io)
        assert got["access_token"] == "refreshed-user-tok"

        # When refresh fails, falls back to get_user_token_full_flow
        exchange_resp = make_http_response(
            json_data={
                "access_token": "exchanged-user-tok",
                "refresh_token": "new-r-tok",
                "expires_in": 7200,
            }
        )

        real_sleep = time.sleep

        def deliver_code_soon():
            real_sleep(0.02)
            tokens.set_oauth_callback_code("  callback-code-xyz  ")

        monkeypatch.setattr(tokens, "OAUTH_CODE_TIMEOUT_SECONDS", 2)
        monkeypatch.setattr(tokens.time, "sleep", lambda s: real_sleep(min(s, 0.01)))

        fail_refresh = make_http_response(status_code=400, text="invalid_grant", raise_http_error=True)
        helper_thread = threading.Thread(target=deliver_code_soon, daemon=True)
        helper_thread.start()
        with patch("tokens.requests.post", side_effect=[fail_refresh, exchange_resp]) as mock_post:
            full_tok = tokens.get_ebay_user_token(expired_user, io)
        helper_thread.join(timeout=1)

        assert full_tok["access_token"] == "exchanged-user-tok"
        assert any("auth.ebay.com/oauth2/authorize" in u for u in io.opened_urls)
        exchange_body = mock_post.call_args_list[1].kwargs["data"]
        assert exchange_body == {
            "grant_type": "authorization_code",
            "code": "callback-code-xyz",
            "redirect_uri": "test-runame",
        }

    def test_get_user_token_full_flow_timeout(self, monkeypatch: pytest.MonkeyPatch):
        io = RecordingIOBridge()
        monkeypatch.setattr(tokens, "OAUTH_CODE_TIMEOUT_SECONDS", -0.1)
        assert tokens.get_user_token_full_flow(io) is None
        assert any("Timed out waiting for code" in m for m in io.logs)


class TestGeminiHelper:
    def test_build_prompt_truncates_description_and_formats_aspect_modes(self):
        long_desc = "X" * 800
        product = {
            "Title": "Bialetti Moka",
            "Brand": "Bialetti",
            "description": long_desc,
            "prodDetails": {"Material": "Aluminium"},
            "productOverview": {"Colour": "Silver"},
        }
        aspects = [
            {
                "localizedAspectName": "Type",
                "aspectConstraint": {"aspectMode": "SELECTION_ONLY"},
                "aspectValues": [{"localizedValue": "Stovetop"}, {"localizedValue": "Pod"}],
            },
            {
                "localizedAspectName": "Model",
                "aspectConstraint": {"aspectMode": "FREE_TEXT"},
                "aspectValues": [{"localizedValue": "IgnoredSuggestionForFreeText"}],
            },
        ]
        prompt = gemini_helper._build_prompt(product, aspects)
        assert "Title: Bialetti Moka" in prompt
        assert "Brand: Bialetti" in prompt
        assert ("X" * 600) in prompt
        assert ("X" * 601) not in prompt
        assert "- Type (mode=SELECTION_ONLY) choices: Stovetop, Pod" in prompt
        assert "- Model (mode=FREE_TEXT)" in prompt
        assert "IgnoredSuggestionForFreeText" not in prompt

    def test_suggest_item_specifics_returns_empty_when_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "")
        assert gemini_helper.suggest_item_specifics_with_gemini({"Title": "A"}, []) == {}

        monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "key")
        monkeypatch.setattr(gemini_helper, "genai", None)
        assert gemini_helper.suggest_item_specifics_with_gemini({"Title": "A"}, []) == {}

    def test_suggest_item_specifics_parses_markdown_json_and_validates_selection_only(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        aspects = [
            {
                "localizedAspectName": "Type",
                "aspectConstraint": {"aspectMode": "SELECTION_ONLY"},
                "aspectValues": [{"localizedValue": "Stovetop"}, {"localizedValue": "Electric"}],
            },
            {
                "localizedAspectName": "Finish",
                "aspectConstraint": {"aspectMode": "SELECTION_ONLY"},
                "aspectValues": [{"localizedValue": "Matte"}, {"localizedValue": "Glossy"}],
            },
            {
                "localizedAspectName": "Model",
                "aspectConstraint": {"aspectMode": "FREE_TEXT"},
            },
        ]
        fake_resp = SimpleNamespace(
            text='```json\n{"Type": "stovetop", "Finish": "InvalidChoice", "Model": "  Moka 6  "}\n```'
        )
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = fake_resp
        fake_genai = SimpleNamespace(Client=MagicMock(return_value=fake_client))

        monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "test-gemini-key")
        monkeypatch.setattr(gemini_helper, "genai", fake_genai)

        result = gemini_helper.suggest_item_specifics_with_gemini({"Title": "Coffee Maker"}, aspects)
        assert result == {"Type": "Stovetop", "Model": "Moka 6"}

    @pytest.mark.parametrize(
        "response_obj,expected",
        [
            (SimpleNamespace(text="", output_text='{"Brand": "FromOutputText"}'), {"Brand": "FromOutputText"}),
            (
                SimpleNamespace(
                    text=None,
                    output_text=None,
                    candidates=[
                        SimpleNamespace(
                            content=SimpleNamespace(parts=[SimpleNamespace(text='{"Brand": "FromCandidatePart"}')])
                        )
                    ],
                ),
                {"Brand": "FromCandidatePart"},
            ),
            (SimpleNamespace(text="", output_text="", candidates=[]), {}),
            (SimpleNamespace(text="not-json-at-all"), {}),
            (SimpleNamespace(text='["a", "list", "not", "dict"]'), {}),
        ],
    )
    def test_suggest_item_specifics_response_shapes_and_error_handling(
        self, response_obj, expected, monkeypatch: pytest.MonkeyPatch
    ):
        aspects = [{"localizedAspectName": "Brand", "aspectConstraint": {"aspectMode": "FREE_TEXT"}}]
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = response_obj
        fake_genai = SimpleNamespace(Client=MagicMock(return_value=fake_client))

        monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "test-gemini-key")
        monkeypatch.setattr(gemini_helper, "genai", fake_genai)

        assert gemini_helper.suggest_item_specifics_with_gemini({"Title": "Item"}, aspects) == expected
