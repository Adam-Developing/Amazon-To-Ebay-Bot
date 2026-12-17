from __future__ import annotations

import socket
from pathlib import Path

import pytest
import requests

import amazon
import gemini_helper
from conftest import LiveNetworkAccessBlockedError


@pytest.mark.offline
class TestOfflineIsolationGuard:
    def test_blocks_raw_socket_connect(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(LiveNetworkAccessBlockedError, match="socket.connect"):
                sock.connect(("93.184.216.34", 80))
        finally:
            sock.close()

    def test_blocks_socket_create_connection(self):
        with pytest.raises(LiveNetworkAccessBlockedError, match="create_connection"):
            socket.create_connection(("www.amazon.co.uk", 443), timeout=1)

    def test_blocks_unmocked_requests_get_and_post(self):
        with pytest.raises(LiveNetworkAccessBlockedError, match="Blocked unmocked HTTP GET"):
            requests.get("https://www.amazon.co.uk/dp/B08N5WRWNW")

        with pytest.raises(LiveNetworkAccessBlockedError, match="Blocked unmocked HTTP POST"):
            requests.post("https://api.ebay.com/ws/api.dll", data=b"<xml/>")

    def test_blocks_unmocked_amazon_scraper_live_call(self):
        with pytest.raises(LiveNetworkAccessBlockedError):
            amazon.scrape_amazon("https://www.amazon.co.uk/dp/B08N5WRWNW")

    def test_blocks_unmocked_gemini_live_call(self, monkeypatch: pytest.MonkeyPatch):
        if gemini_helper.genai is None:
            pytest.skip("google-genai not installed")
        monkeypatch.setattr(gemini_helper, "GEMINI_API_KEY", "fake-test-key")
        # suggest_item_specifics_with_gemini catches exceptions and returns {} rather than reaching live servers
        result = gemini_helper.suggest_item_specifics_with_gemini(
            {"Title": "Widget"},
            [{"localizedAspectName": "Brand", "aspectConstraint": {"aspectMode": "FREE_TEXT"}}],
        )
        assert result == {}

    def test_isolates_working_directory_away_from_repo_root(self, repo_root: Path):
        cwd = Path.cwd().resolve()
        assert cwd != repo_root.resolve()
        # Writing relative files must not touch repo_root
        probe = Path("probe_file.txt")
        probe.write_text("isolated", encoding="utf-8")
        assert not (repo_root / "probe_file.txt").exists()
