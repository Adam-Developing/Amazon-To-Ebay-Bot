from __future__ import annotations

import socket
import sys
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest
import requests

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
for _entry in (str(TESTS_DIR), str(REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import CentralFunctions
import delivery
import ebay
import gemini_helper
import tokens
import web_app
from ui_bridge import IOBridge


class LiveNetworkAccessBlockedError(AssertionError):
    """Raised when a test attempts an unmocked connection to a live external service."""


class RecordingIOBridge(IOBridge):
    """Deterministic in-memory IOBridge double for testing interactive workflows."""

    def __init__(
        self,
        text_responses: Optional[List[str]] = None,
        choice_responses: Optional[List[Optional[str]]] = None,
    ) -> None:
        super().__init__()
        self.logs: List[str] = []
        self.opened_urls: List[str] = []
        self.text_prompts: List[Dict[str, Any]] = []
        self.choice_prompts: List[Dict[str, Any]] = []
        self._text_responses = list(text_responses or [])
        self._choice_responses = list(choice_responses or [])

    def log(self, msg: str) -> None:
        self.logs.append(str(msg))

    def prompt_text(
        self,
        prompt: str,
        default: str = "",
        options: List[str] | None = None,
    ) -> str:
        self.text_prompts.append(
            {"prompt": prompt, "default": default, "options": list(options or [])}
        )
        if self._text_responses:
            return self._text_responses.pop(0)
        return default

    def prompt_choice(self, prompt: str, options: List[str]) -> Optional[str]:
        self.choice_prompts.append({"prompt": prompt, "options": list(options)})
        if self._choice_responses:
            return self._choice_responses.pop(0)
        return options[0] if options else None

    def open_url(self, url: str) -> None:
        self.opened_urls.append(url)


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def recording_io() -> RecordingIOBridge:
    return RecordingIOBridge()


@pytest.fixture(autouse=True)
def block_all_live_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee that no test can ever make real network, API, or browser calls."""

    def _blocked_socket_connect(self: Any, address: Any) -> None:
        raise LiveNetworkAccessBlockedError(
            f"Blocked live socket.connect to {address!r} during offline test run."
        )

    def _blocked_socket_connect_ex(self: Any, address: Any) -> int:
        raise LiveNetworkAccessBlockedError(
            f"Blocked live socket.connect_ex to {address!r} during offline test run."
        )

    def _blocked_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        raise LiveNetworkAccessBlockedError(
            f"Blocked live socket.create_connection to {address!r} during offline test run."
        )

    def _blocked_requests_send(
        self: Any, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        raise LiveNetworkAccessBlockedError(
            f"Blocked unmocked HTTP {request.method} request to {request.url!r}."
        )

    monkeypatch.setattr(socket.socket, "connect", _blocked_socket_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_socket_connect_ex)
    monkeypatch.setattr(socket, "create_connection", _blocked_create_connection)
    monkeypatch.setattr(requests.sessions.Session, "send", _blocked_requests_send)

    # Also guard httpx (used under the hood by google-genai) if installed.
    try:
        import httpx

        def _blocked_httpx_send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
            raise LiveNetworkAccessBlockedError(
                f"Blocked unmocked httpx {request.method} request to {str(request.url)!r}."
            )

        async def _blocked_async_httpx_send(
            self: Any, request: Any, *args: Any, **kwargs: Any
        ) -> Any:
            raise LiveNetworkAccessBlockedError(
                f"Blocked unmocked async httpx {request.method} request to {str(request.url)!r}."
            )

        monkeypatch.setattr(httpx.Client, "send", _blocked_httpx_send)
        monkeypatch.setattr(httpx.AsyncClient, "send", _blocked_async_httpx_send)
    except ImportError:
        pass

    # Prevent OS browser windows from launching during tests.
    monkeypatch.setattr(webbrowser, "open", lambda *args, **kwargs: True)
    if hasattr(
        __import__("os"), "startfile"
    ):
        monkeypatch.setattr("os.startfile", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def isolate_workspace_and_module_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Isolate CWD, .env, token files, caches, and Flask globals per test."""
    monkeypatch.chdir(tmp_path)

    # Set predictable dummy environment defaults without touching the real .env file.
    isolated_env = tmp_path / ".env"
    isolated_env.write_text(
        "EBAY_CLIENT_ID=test-app-id\n"
        "EBAY_CLIENT_SECRET=test-cert-id\n"
        "EBAY_DEV_ID=test-dev-id\n"
        "EBAY_RUNAME=test-runame\n"
        "EBAY_REDIRECT_URI_HOST=http://localhost:5000/callback\n"
        "SELLER_PAY_FEE=false\n"
        "CUSTOM_SPECIFICS=false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EBAY_CLIENT_ID", "test-app-id")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "test-cert-id")
    monkeypatch.setenv("EBAY_DEV_ID", "test-dev-id")
    monkeypatch.setenv("EBAY_RUNAME", "test-runame")
    monkeypatch.setenv("EBAY_REDIRECT_URI_HOST", "http://localhost:5000/callback")
    monkeypatch.setenv("SELLER_PAY_FEE", "false")
    monkeypatch.setenv("CUSTOM_SPECIFICS", "false")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    # Isolate tokens.py file paths and state.
    oauth_file = tmp_path / "oauth_callback_code.txt"
    monkeypatch.setattr(tokens, "_ENV_PATH", str(isolated_env))
    monkeypatch.setattr(tokens, "TOKENS_FILE", str(tmp_path / "ebay_tokens.json"))
    monkeypatch.setattr(tokens, "_oauth_code_file_path", lambda: str(oauth_file))
    monkeypatch.setattr(tokens, "CLIENT_ID", "test-app-id")
    monkeypatch.setattr(tokens, "CLIENT_SECRET", "test-cert-id")
    monkeypatch.setattr(tokens, "DEV_ID", "test-dev-id")
    monkeypatch.setattr(tokens, "RUNAME", "test-runame")
    monkeypatch.setattr(tokens, "REDIRECT_URI_HOST", "http://localhost:5000/callback")
    tokens._OAUTH_CODE_VALUE = None
    tokens._OAUTH_CODE_EVENT.clear()

    # Isolate gemini_helper defaults so real GEMINI_API_KEY from .env never leaks in.
    monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "")
    monkeypatch.setattr(gemini_helper, "GEMINI_MODEL", "gemini-1.5-flash")

    # Clear CentralFunctions & delivery caches.
    CentralFunctions._CATEGORY_TREE_CACHE.clear()
    CentralFunctions._TAXONOMY_CACHE.clear()
    monkeypatch.setattr(CentralFunctions, "FIXED_FEE", 0.72)
    delivery._EBAY_RULES_CACHE.clear()
    monkeypatch.setattr(delivery, "_EBAY_RULES_CACHE_UNTIL", 0.0)

    # Reset ebay.py module config.
    monkeypatch.setattr(ebay, "OPEN_LISTING_PAGE", "edit")

    # Reset web_app global state & point activity logs to tmp_path.
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(web_app, "ACTIVITY_LOG_DIR", str(log_dir))
    monkeypatch.setattr(web_app, "ACTIVITY_LOG_TXT", str(log_dir / "activity_log.txt"))
    monkeypatch.setattr(web_app, "UPDATE_WAIT_SECONDS", 0.05)

    web_app.cancellation_event.clear()
    web_app.bulk_cancel_event.clear()
    web_app.bulk_pause_event.set()
    web_app.WEB_IO.suppress_cancellation = False
    web_app.WEB_IO.active_window_id = None

    with web_app.STATE_LOCK:
        web_app.STATE["product"] = None
        web_app.STATE["processing"] = False
        web_app.STATE["status"] = {
            "label": "Idle",
            "message": "Ready to start.",
            "tone": "idle",
        }
        web_app.STATE["bulk"] = {
            "running": False,
            "paused": False,
            "cancelled": False,
            "processed": 0,
            "total": 0,
            "items": [],
        }
    with web_app.LOG_LOCK:
        web_app.LOG_ENTRIES.clear()
        web_app.LOG_COUNTER = 0
    with web_app.PROMPT_LOCK:
        web_app.PROMPT_EVENTS.clear()
        web_app.ACTIVE_PROMPT = None
        web_app.PROMPT_COUNTER = 0
    with web_app.OPEN_URL_LOCK:
        web_app.OPEN_URLS.clear()
    with web_app.UPDATE_CONDITION:
        web_app.UPDATE_COUNTER = 0

    yield tmp_path

    # Post-test cleanup of caches & threading events.
    CentralFunctions._CATEGORY_TREE_CACHE.clear()
    CentralFunctions._TAXONOMY_CACHE.clear()
    delivery._EBAY_RULES_CACHE.clear()
    tokens._OAUTH_CODE_VALUE = None
    tokens._OAUTH_CODE_EVENT.clear()
    web_app.cancellation_event.clear()
    web_app.bulk_cancel_event.clear()
    web_app.bulk_pause_event.set()


@pytest.fixture
def sample_tokens_file(tmp_path: Path) -> Path:
    """Create a valid mock ebay_tokens.json in the isolated temp working directory."""
    import json
    import time

    now = time.time()
    payload = {
        "application_token": {
            "access_token": "mock-app-access-token",
            "expires_in": 7200,
            "timestamp": now,
        },
        "user_token": {
            "access_token": "mock-user-access-token",
            "refresh_token": "mock-user-refresh-token",
            "expires_in": 7200,
            "timestamp": now,
        },
    }
    token_path = tmp_path / "ebay_tokens.json"
    token_path.write_text(json.dumps(payload), encoding="utf-8")
    return token_path


@pytest.fixture
def make_http_response():
    """Factory fixture building mock requests.Response-like objects."""

    def _make(
        *,
        status_code: int = 200,
        json_data: Any = None,
        text: str = "",
        content: Optional[bytes] = None,
        raise_http_error: bool = False,
    ) -> Mock:
        resp = Mock(spec=requests.Response)
        resp.status_code = status_code
        resp.ok = 200 <= status_code < 400
        if json_data is not None:
            import json as _json

            resp.json.return_value = json_data
            if not text:
                text = _json.dumps(json_data)
        else:
            resp.json.side_effect = ValueError("No JSON body")
        resp.text = text
        resp.content = content if content is not None else text.encode("utf-8")
        if raise_http_error or status_code >= 400:
            err = requests.exceptions.HTTPError(f"HTTP {status_code}", response=resp)
            resp.raise_for_status.side_effect = err
        else:
            resp.raise_for_status.return_value = None
        return resp

    return _make
