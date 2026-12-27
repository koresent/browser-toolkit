import unittest
from unittest.mock import MagicMock, patch
from browser_toolkit.navigation import safe_goto, settle_pending_navigation


class TestSafeGoto(unittest.TestCase):
    def test_safe_goto_success(self):
        page = MagicMock()
        mock_response = MagicMock()
        page.goto.return_value = mock_response

        res = safe_goto(page, "https://example.com")
        page.goto.assert_called_once_with(
            "https://example.com",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        self.assertEqual(res, mock_response)

    def test_safe_goto_handles_ns_binding_aborted(self):
        page = MagicMock()
        page.goto.side_effect = Exception("Page.goto: NS_BINDING_ABORTED")

        res = safe_goto(page, "https://chatgpt.com")
        self.assertIsNone(res)
        page.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=15000)

    def test_safe_goto_handles_net_err_aborted(self):
        page = MagicMock()
        page.goto.side_effect = Exception("net::ERR_ABORTED")

        res = safe_goto(page, "https://chatgpt.com")
        self.assertIsNone(res)
        page.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=15000)

    def test_safe_goto_raises_other_errors(self):
        page = MagicMock()
        page.goto.side_effect = ValueError("Fatal protocol error")

        with self.assertRaises(ValueError):
            safe_goto(page, "https://example.com")


class TestSettlePendingNavigation(unittest.TestCase):
    def test_noop_when_title_is_normal(self):
        page = MagicMock()
        page.title.return_value = "Argo CD"
        recovered = settle_pending_navigation(page, fallback_url="https://example.com", grace_ms=0)
        self.assertFalse(recovered)
        page.goto.assert_not_called()

    def test_waits_until_loading_clears(self):
        page = MagicMock()
        page.title.side_effect = [
            "Loading https://example.com/auth/login",
            "Loading https://example.com/auth/login",
            "Applications Tiles - Argo CD",
        ]
        recovered = settle_pending_navigation(
            page, fallback_url="https://example.com/apps", wait_seconds=2.0, grace_ms=0, poll_ms=10
        )
        self.assertTrue(recovered)
        page.goto.assert_not_called()

    def test_retries_pending_loading_url_when_wedged(self):
        page = MagicMock()
        page.title.return_value = "Loading https://example.com/auth/login?return_url=%2Fapps"
        with patch("browser_toolkit.navigation.time.monotonic", side_effect=[0.0, 0.1, 10.0]):
            recovered = settle_pending_navigation(
                page, fallback_url="https://example.com/apps", wait_seconds=5.0, grace_ms=0, poll_ms=10
            )
        self.assertTrue(recovered)
        page.goto.assert_called_once_with(
            "https://example.com/auth/login?return_url=%2Fapps",
            wait_until="domcontentloaded",
            timeout=15000,
        )

    def test_ignores_non_http_loading_title(self):
        page = MagicMock()
        page.title.return_value = "Loading dashboard..."
        recovered = settle_pending_navigation(page, fallback_url="https://example.com", grace_ms=0)
        self.assertFalse(recovered)
        page.goto.assert_not_called()


if __name__ == "__main__":
    unittest.main()
