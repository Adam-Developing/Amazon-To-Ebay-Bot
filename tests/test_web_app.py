from __future__ import annotations

import io as stdlib_io
import json
import threading
import time
from pathlib import Path
from typing import Callable
from unittest.mock import patch

import pytest
from requests.exceptions import RequestException

import tokens
import web_app


@pytest.fixture
def client():
    web_app.app.config["TESTING"] = True
    with web_app.app.test_client() as test_client:
        yield test_client


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("Timed out waiting for background condition in web_app test.")


class TestWebRoutesStateLogsAndUpdates:
    def test_index_bulk_and_oauth_callback_routes(self, client):
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert b"Amazon" in r_index.data or b"eBay" in r_index.data

        r_bulk = client.get("/bulk")
        assert r_bulk.status_code == 200

        r_cb_fail = client.get("/callback")
        assert r_cb_fail.status_code == 400

        r_cb_ok = client.get("/callback?code=oauth-cb-999")
        assert r_cb_ok.status_code == 200
        assert b"Authentication Successful" in r_cb_ok.data
        with tokens._OAUTH_CODE_LOCK:
            assert tokens._poll_oauth_code() == "oauth-cb-999"

    def test_state_logs_activity_file_open_urls_and_updates_endpoints(
        self, client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        s0 = client.get("/api/state").get_json()
        assert s0["product_loaded"] is False
        assert s0["processing"] is False
        assert s0["status"]["label"] == "Idle"

        # Post logs and verify incremental retrieval + disk persistence
        assert client.post("/api/log", json={"message": "First log line"}).get_json() == {"ok": True}
        assert client.post("/api/log", json={"message": "   "}).get_json() == {"ok": True}
        assert client.post("/api/log", json={"message": "Second log line"}).get_json() == {"ok": True}

        all_logs = client.get("/api/logs?since=0").get_json()
        assert len(all_logs["entries"]) == 2
        first_id = all_logs["entries"][0]["id"]
        delta_logs = client.get(f"/api/logs?since={first_id}").get_json()
        assert len(delta_logs["entries"]) == 1
        assert "Second log line" in delta_logs["entries"][0]["message"]

        activity_file = Path(web_app.ACTIVITY_LOG_TXT)
        assert activity_file.exists()
        assert "First log line" in activity_file.read_text(encoding="utf-8")

        # Ring-buffer cap enforcement
        monkeypatch.setattr(web_app, "MAX_LOG_ENTRIES", 3)
        for idx in range(5):
            web_app._append_log(f"Entry {idx}")
        capped = client.get("/api/logs?since=0").get_json()
        assert len(capped["entries"]) == 3
        assert "Entry 4" in capped["entries"][-1]["message"]

        # Open URLs drain strictly per window_id
        web_app._queue_open_url("https://example.com/a1", "win-A")
        web_app._queue_open_url("https://example.com/b1", "win-B")
        assert client.get("/api/open-urls").get_json() == {"urls": []}
        assert client.get("/api/open-urls?window_id=win-A").get_json() == {
            "urls": ["https://example.com/a1"]
        }
        # Second poll for win-A is drained, while win-B is still queued
        assert client.get("/api/open-urls?window_id=win-A").get_json() == {"urls": []}
        assert client.get("/api/open-urls?window_id=win-B").get_json() == {
            "urls": ["https://example.com/b1"]
        }

        # Updates endpoint validation and immediate responses
        assert client.get("/api/updates?since=-5").status_code == 400
        cur = client.get("/api/updates?since=0").get_json()["update_id"]
        assert cur > 0
        # Future since returns current UPDATE_COUNTER immediately
        assert client.get(f"/api/updates?since={cur + 500}").get_json()["update_id"] == cur


class TestInteractivePromptsAndCancellation:
    def test_prompt_text_and_choice_round_trip_via_http_api(self, client):
        results = {}

        def worker():
            results["text"] = web_app.WEB_IO.prompt_text(
                "Enter Brand:", default="DefaultBrand", options=["Acme", "Bialetti"]
            )
            results["explicit_choice"] = web_app.WEB_IO.prompt_choice(
                "Pick Type:", ["Stovetop", "Electric"]
            )
            results["fallback_choice"] = web_app.WEB_IO.prompt_choice(
                "Pick Fallback:", ["Stovetop", "Electric"]
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()

        # Wait for text prompt to appear
        _wait_until(lambda: client.get("/api/prompts").get_json()["prompt"] is not None)
        p1 = client.get("/api/prompts").get_json()["prompt"]
        assert p1["type"] == "text"
        assert p1["options"] == ["Acme", "Bialetti"]

        # Unknown prompt id returns ok: False
        assert client.post("/api/prompts/99999", json={"value": "x"}).get_json() == {"ok": False}

        # Resolve text prompt
        assert client.post(f"/api/prompts/{p1['id']}", json={"value": "Bialetti"}).get_json() == {
            "ok": True
        }

        # Wait for first choice prompt and pick "Electric"
        _wait_until(
            lambda: (client.get("/api/prompts").get_json()["prompt"] or {}).get("prompt") == "Pick Type:"
        )
        p2 = client.get("/api/prompts").get_json()["prompt"]
        assert client.post(f"/api/prompts/{p2['id']}", json={"value": "Electric"}).get_json() == {
            "ok": True
        }

        # Wait for second choice prompt and resolve with None -> falls back to options[0]
        _wait_until(
            lambda: (client.get("/api/prompts").get_json()["prompt"] or {}).get("prompt") == "Pick Fallback:"
        )
        p3 = client.get("/api/prompts").get_json()["prompt"]
        assert client.post(f"/api/prompts/{p3['id']}", json={"value": None}).get_json() == {
            "ok": True
        }

        t.join(timeout=2)
        assert not t.is_alive()
        assert results == {
            "text": "Bialetti",
            "explicit_choice": "Electric",
            "fallback_choice": "Stovetop",
        }

    def test_cancel_all_unblocks_waiting_prompt_with_operation_cancelled(self, client):
        caught = []

        def blocked_worker():
            try:
                web_app.WEB_IO.prompt_text("Waiting forever:", default="")
            except web_app.OperationCancelled as exc:
                caught.append(str(exc))

        t = threading.Thread(target=blocked_worker, daemon=True)
        t.start()
        _wait_until(lambda: client.get("/api/prompts").get_json()["prompt"] is not None)

        r = client.post("/api/cancel-all")
        assert r.status_code == 200
        t.join(timeout=2)
        assert not t.is_alive()
        assert len(caught) == 1
        assert client.get("/api/prompts").get_json()["prompt"] is None


class TestSingleItemAndAuthEndpoints:
    def test_load_json_valid_missing_corrupt_and_oversized(
        self, client, monkeypatch: pytest.MonkeyPatch
    ):
        assert client.post("/api/load-json", data={}).status_code == 400

        bad_data = {"file": (stdlib_io.BytesIO(b"{not-json"), "broken.json")}
        assert client.post("/api/load-json", data=bad_data, content_type="multipart/form-data").status_code == 400

        payload = {
            "URL": "https://www.amazon.co.uk/dp/B01",
            "Title": "Loaded Product",
            "Price": 19.99,
            "quantity": 2,
            "sellerNote": "Cupboard 3",
        }
        good_data = {
            "file": (stdlib_io.BytesIO(json.dumps(payload).encode("utf-8")), "product.json")
        }
        res = client.post("/api/load-json", data=good_data, content_type="multipart/form-data")
        assert res.status_code == 200
        assert res.get_json() == {
            "ok": True,
            "url": "https://www.amazon.co.uk/dp/B01",
            "quantity": 2,
            "seller_note": "Cupboard 3",
        }
        assert client.get("/api/state").get_json()["product_loaded"] is True

        # Oversized upload check (> MAX_UPLOAD_BYTES)
        monkeypatch.setattr(web_app, "MAX_UPLOAD_BYTES", 32)
        big_data = {"file": (stdlib_io.BytesIO(b"x" * 64), "huge.json")}
        assert client.post("/api/load-json", data=big_data, content_type="multipart/form-data").status_code == 413

    def test_auth_and_logout_background_flows_and_busy_guard(self, client):
        # Busy guard rejects concurrent requests when processing=True
        web_app._set_processing(True)
        assert client.post("/api/auth", json={}).status_code == 400
        assert client.post("/api/logout", json={}).status_code == 400
        assert client.post("/api/scrape", json={"url": "https://www.amazon.co.uk/dp/B1"}).status_code == 400
        assert client.post("/api/list", json={}).status_code == 400
        web_app._set_processing(False)

        # Successful /api/auth
        with (
            patch("web_app.load_tokens", return_value={}),
            patch("web_app.get_application_token", return_value={"access_token": "app-t"}),
            patch("web_app.get_ebay_user_token", return_value={"access_token": "usr-t"}),
            patch("web_app.save_tokens") as mock_save,
        ):
            r = client.post("/api/auth", json={"window_id": "w1"})
            assert r.status_code == 200
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )
        assert web_app.STATE["status"]["tone"] == "success"
        assert mock_save.call_count == 2

        # Failed /api/auth when application token fails
        with (
            patch("web_app.load_tokens", return_value={}),
            patch("web_app.get_application_token", return_value=None),
        ):
            client.post("/api/auth", json={})
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )
        assert web_app.STATE["status"]["tone"] == "error"

        # Successful /api/logout
        with patch("web_app.clear_user_token", return_value=True):
            r_out = client.post("/api/logout", json={})
            assert r_out.status_code == 200
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )
        assert web_app.STATE["status"]["message"] == "Logged out from eBay."

    def test_scrape_and_list_endpoints_success_and_network_errors(
        self, client, tmp_path: Path
    ):
        # Missing URL -> 400; listing before scraping -> 400
        assert client.post("/api/scrape", json={"url": "  "}).status_code == 400
        assert client.post("/api/list", json={}).status_code == 400

        scraped_product = {
            "URL": "https://www.amazon.co.uk/dp/B0SCRAPE",
            "Title": "Scraped Coffee Pot",
            "Price": 24.99,
        }
        with patch("web_app.scrape_amazon", return_value=scraped_product) as mock_scrape:
            r_scrape = client.post(
                "/api/scrape",
                json={
                    "url": "https://www.amazon.co.uk/dp/B0SCRAPE",
                    "note": "Bin 9",
                    "quantity": "4",
                    "custom_specs": "Colour: Silver | Material: Steel",
                    "window_id": "win-1",
                },
            )
            assert r_scrape.status_code == 200
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )

        mock_scrape.assert_called_once_with(
            "https://www.amazon.co.uk/dp/B0SCRAPE",
            note="Bin 9",
            quantity=4,
            custom_specifics={"Colour": "Silver", "Material": "Steel"},
            io=web_app.WEB_IO,
        )
        assert (tmp_path / "product.json").exists()
        assert client.get("/api/state").get_json()["product_loaded"] is True

        # Scrape network exception sets error tone
        with patch("web_app.scrape_amazon", side_effect=RequestException("connection reset")):
            client.post("/api/scrape", json={"url": "https://www.amazon.co.uk/dp/B0FAIL"})
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )
        assert web_app.STATE["status"]["tone"] == "error"

        # Restore product and run /api/list happy path
        web_app._set_product(scraped_product)
        with (
            patch("web_app._ensure_ebay_auth", return_value={"application_token": {}, "user_token": {}}),
            patch("web_app.list_on_ebay", return_value={"ok": True, "item_id": "287555444333"}),
        ):
            r_list = client.post("/api/list", json={"window_id": "win-1"})
            assert r_list.status_code == 200
            _wait_until(
                lambda: not web_app._is_processing()
                and web_app.STATE["status"]["tone"] != "working"
            )
        assert "287555444333" in web_app.STATE["status"]["message"]


class TestBulkPipelinePauseCancelAndResetWorkspace:
    def test_listing_failure_reason_hides_best_offer_side_warning(self):
        assert web_app._listing_failure_reason(None) == "Listing failed."
        result = {
            "ok": False,
            "errors": [
                {"long": "If sold by Best Offer, immediate payment is disabled."},
                {"long": "The item specific Brand is missing."},
            ],
        }
        reason = web_app._listing_failure_reason(result)
        assert "Brand is missing" in reason
        assert "Best Offer" not in reason

        assert (
            web_app._listing_failure_reason({"ok": False, "error": "missing_tokens"})
            == "Listing failed: missing tokens"
        )

    def test_bulk_preview_and_multi_item_prefetch_pipeline(self, client, tmp_path: Path):
        bulk_text = """
        1
        First Bulk Item
        https://www.amazon.co.uk/dp/B000000001

        2
        Note: Loft 2
        Second Duplicate Item
        https://www.amazon.co.uk/dp/B000000002

        3
        Third Scrape Failure Item
        https://www.amazon.co.uk/dp/B000000003
        """
        prev = client.post("/api/bulk/preview", json={"text": bulk_text}).get_json()
        assert prev["ok"] is True
        assert len(prev["items"]) == 3
        assert [it["status"] for it in prev["items"]] == ["Ready", "Ready", "Ready"]

        assert client.post("/api/bulk/process", json={"text": ""}).status_code == 400
        assert client.post("/api/bulk/process", json={"text": "No urls here"}).status_code == 400

        def fake_scrape(url, note="", quantity=1, custom_specifics=None, io=None):
            if url.endswith("3"):
                raise RequestException("404 Not Found")
            return {"URL": url, "Title": f"Scraped {url[-1]}", "Price": 15.0}

        def fake_list(product, io):
            if product["URL"].endswith("1"):
                return {"ok": True, "item_id": "100000000001"}
            return {
                "ok": True,
                "result": "duplicate_handled",
                "existing_item_id": "200000000002",
                "quantity_updated": True,
                "updated_quantity": 5,
                "note_appended": True,
            }

        with (
            patch("web_app._ensure_ebay_auth", return_value={"application_token": {}, "user_token": {}}),
            patch("web_app.scrape_amazon", side_effect=fake_scrape),
            patch("web_app.list_on_ebay", side_effect=fake_list),
        ):
            r_proc = client.post("/api/bulk/process", json={"text": bulk_text, "window_id": "w-bulk"})
            assert r_proc.status_code == 200
            _wait_until(lambda: not web_app._is_bulk_running(), timeout=5.0)

        bulk_state = client.get("/api/state").get_json()["bulk"]
        assert bulk_state["processed"] == 2
        assert bulk_state["total"] == 3
        items = bulk_state["items"]
        assert items[0]["status"] == "Listed"
        assert "100000000001" in items[0]["message"]
        assert items[1]["status"] == "Listed"
        assert "Duplicate of 200000000002: quantity now 5, note appended." == items[1]["message"]
        assert items[2]["status"] == "Failed"
        assert "404 Not Found" in items[2]["message"]
        assert (tmp_path / "bulk_products" / "product_1.json").exists()
        assert (tmp_path / "bulk_products" / "product_2.json").exists()

    def test_bulk_pause_resume_and_cancel_controls(self, client):
        # Not running -> 400
        assert client.post("/api/bulk/pause").status_code == 400
        assert client.post("/api/bulk/cancel").status_code == 400

        first_listing_entered = threading.Event()
        release_first_listing = threading.Event()

        def slow_list(product, io):
            first_listing_entered.set()
            release_first_listing.wait(timeout=2.0)
            return {"ok": True, "item_id": "555"}

        bulk_text = (
            "1\nhttps://www.amazon.co.uk/dp/B000000010\n\n"
            "2\nhttps://www.amazon.co.uk/dp/B000000020\n"
        )
        with (
            patch("web_app._ensure_ebay_auth", return_value={"application_token": {}, "user_token": {}}),
            patch("web_app.scrape_amazon", return_value={"URL": "u", "Title": "T", "Price": 10.0}),
            patch("web_app.list_on_ebay", side_effect=slow_list),
        ):
            assert client.post("/api/bulk/process", json={"text": bulk_text}).status_code == 200
            assert first_listing_entered.wait(timeout=2.0)

            # Reject starting another bulk run while running
            assert client.post("/api/bulk/process", json={"text": bulk_text}).status_code == 400

            # Toggle pause ON then OFF, then cancel
            p_on = client.post("/api/bulk/pause").get_json()
            assert p_on == {"ok": True, "paused": True}
            p_off = client.post("/api/bulk/pause").get_json()
            assert p_off == {"ok": True, "paused": False}

            c_res = client.post("/api/bulk/cancel").get_json()
            assert c_res == {"ok": True}
            release_first_listing.set()
            _wait_until(lambda: not web_app._is_bulk_running(), timeout=3.0)

        final_bulk = client.get("/api/state").get_json()["bulk"]
        assert final_bulk["cancelled"] is True

    def test_reset_workspace_clears_memory_state_and_temp_cache_files(
        self, client, tmp_path: Path
    ):
        # Populate state, logs, open URLs, and temp cache files
        web_app._set_product({"Title": "Temp"})
        web_app._append_log("Temp log")
        web_app._queue_open_url("https://example.com", "w1")

        (tmp_path / "product.json").write_text("{}", encoding="utf-8")
        (tmp_path / "bulk_products").mkdir(exist_ok=True)
        (tmp_path / "bulk_products" / "product_1.json").write_text("{}", encoding="utf-8")
        (tmp_path / "listing_images").mkdir(exist_ok=True)
        (tmp_path / "listing_images" / "img1.jpg").write_bytes(b"img")
        (tmp_path / "logs").mkdir(exist_ok=True)
        (tmp_path / "logs" / "listings.jsonl").write_text('{"keep":true}\n', encoding="utf-8")

        res = client.post("/api/reset-workspace")
        assert res.status_code == 200
        assert res.get_json() == {"ok": True}

        state = client.get("/api/state").get_json()
        assert state["product_loaded"] is False
        assert state["status"]["label"] == "Idle"
        assert not (tmp_path / "product.json").exists()
        assert list((tmp_path / "bulk_products").iterdir()) == []
        assert list((tmp_path / "listing_images").iterdir()) == []
        # Persistent listing log file must NOT be deleted by workspace reset
        assert (tmp_path / "logs" / "listings.jsonl").exists()
