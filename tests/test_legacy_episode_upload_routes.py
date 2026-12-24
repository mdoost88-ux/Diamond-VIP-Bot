"""Regression tests for the retained legacy episode-upload routes after retiring the independent uploader."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class LegacyEpisodeUploadRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_legacy_single_and_batch_upload_routes_remain(self):
        for marker in (
            "episode_batch_collect",
            "product_file",
            "episode_batch_start_all_",
            "episode_batch_resume_",
        ):
            self.assertIn(marker, self.source)

    def test_independent_upload_helpers_and_entry_menu_are_removed(self):
        self.assertNotIn("def _ind_upload_", self.source)
        self.assertNotIn('if action == "upload_files":', self.source)
        self.assertNotIn('if state == "ind_upload_count":', self.source)
        self.assertNotIn('("📤 آپلود فایل", "upload_files")', self.source)
        self.assertNotIn('callback_data=f"ind_up_', self.source)

    def test_old_telegram_buttons_show_retirement_guidance(self):
        self.assertIn('if action == "upload_files" or action.startswith("ind_up_"):', self.source)
        self.assertIn("برای افزودن قسمت از بخش «افزودن قسمت» استفاده کنید.", self.source)

    def test_stale_independent_state_is_cleared_before_legacy_media_handler(self):
        retired = self.source.index('if context.user_data.get("admin_state") in ("ind_upload_collect", "ind_upload_count"):')
        legacy = self.source.index('active_batch = context.user_data.get("episode_batch_collect")')
        self.assertLess(retired, legacy)
        self.assertIn('context.user_data["admin_state"] = None', self.source[retired:legacy])
        self.assertIn("return", self.source[retired:legacy])

    def test_stale_independent_text_state_is_cleared(self):
        marker = 'if state in ("ind_upload_collect", "ind_upload_count"):'
        self.assertIn(marker, self.source)
        self.assertIn("مسیر مستقل آپلود فایل دیگر فعال نیست.", self.source)

    def test_independent_database_tables_are_retained_without_deletion(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS independent_upload_sessions", self.source)
        self.assertIn("CREATE TABLE IF NOT EXISTS independent_upload_items", self.source)
        self.assertNotIn("DROP TABLE independent_upload_sessions", self.source)
        self.assertNotIn("DROP TABLE independent_upload_items", self.source)


if __name__ == "__main__":
    unittest.main()
