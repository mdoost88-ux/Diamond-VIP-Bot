"""Regression tests for the isolated filename-mapped episode uploader."""
import ast
import re
import sqlite3
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_classifier():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {"_episode_filename_number", "_ind_upload_classify_number"}
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    if {node.name for node in nodes} != wanted:
        raise AssertionError("Independent upload filename helpers are missing")
    namespace = {"re": re}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_ind_upload_classify_number"]


class IndependentUploadClassificationTests(unittest.TestCase):
    def setUp(self):
        self.classify = load_classifier()

    def test_filename_number_maps_to_the_matching_selected_slot_not_receive_order(self):
        self.assertEqual(
            self.classify("Series_Episode_05.mp4", [2, 5, 9], [], 3, 0),
            (5, "accepted", None),
        )

    def test_missing_filename_number_waits_for_admin_decision(self):
        number, status, reason = self.classify("series-final.mp4", [1, 2], [], 2, 0)
        self.assertIsNone(number)
        self.assertEqual(status, "pending_number")
        self.assertTrue(reason)

    def test_number_outside_selected_slots_is_not_counted(self):
        number, status, _ = self.classify("Episode_08.mp4", [1, 2, 3], [], 2, 0)
        self.assertIsNone(number)
        self.assertEqual(status, "pending_number")

    def test_already_used_slot_is_not_counted_twice(self):
        number, status, _ = self.classify("Episode_02.mp4", [1, 2, 3], [2], 3, 1)
        self.assertIsNone(number)
        self.assertEqual(status, "pending_number")

    def test_expected_count_caps_accepted_files(self):
        number, status, _ = self.classify("Episode_03.mp4", [1, 2, 3, 4], [1, 2], 2, 2)
        self.assertIsNone(number)
        self.assertEqual(status, "pending_number")


class IndependentUploadIsolationTests(unittest.TestCase):
    def test_separate_tables_and_early_media_intercept_exist(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS independent_upload_sessions", source)
        self.assertIn("CREATE TABLE IF NOT EXISTS independent_upload_items", source)
        media = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
        )
        lines = {
            node.lineno: node for node in ast.walk(media)
            if isinstance(node, ast.Call)
        }
        independent_line = next(
            line for line, node in lines.items()
            if isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "admin_state"
        )
        legacy_recovery_line = next(
            line for line, node in lines.items()
            if isinstance(node.func, ast.Name)
            and node.func.id == "_load_episode_batch_collecting"
        )
        self.assertLess(independent_line, legacy_recovery_line)

    def test_series_selection_shows_empty_slots_and_two_count_modes(self):
        source = SOURCE.read_text(encoding="utf-8")
        series_flow = source.split('if action.startswith("ind_up_series_"):', 1)[1].split(
            'if action.startswith("ind_up_count_"):', 1
        )[0]
        self.assertIn("قسمت‌های خالی", series_flow)
        self.assertIn('callback_data=f"ind_up_all_{parent_id}"', series_flow)
        self.assertIn('callback_data=f"ind_up_count_{parent_id}"', series_flow)

    def test_all_mode_uses_current_empty_slot_count_without_manual_prompt(self):
        source = SOURCE.read_text(encoding="utf-8")
        all_flow = source.split('if action.startswith("ind_up_all_"):', 1)[1].split(
            'if action.startswith("ind_up_assign_"):', 1
        )[0]
        self.assertIn("_ind_upload_create_session(", all_flow)
        self.assertIn("parent_id, len(missing), missing", all_flow)
        self.assertNotIn('context.user_data["admin_state"] = "ind_upload_count"', all_flow)

    def test_manual_count_mode_uses_entered_count_and_all_empty_slots_as_targets(self):
        source = SOURCE.read_text(encoding="utf-8")
        count_flow = source.split('if state == "ind_upload_count":', 1)[1].split(
            'if state == "admin_role_user_id":', 1
        )[0]
        self.assertIn("_episode_missing_slots(int(parent_id), parent", count_flow)
        self.assertIn("int(raw_count) <= len(selected)", count_flow)
        self.assertNotIn("min(100", count_flow)
        self.assertIn("parent_id, int(raw_count), selected", count_flow)


    def test_independent_uploader_does_not_use_legacy_filename_duplicate_check(self):
        source = SOURCE.read_text(encoding="utf-8")
        media = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
        )
        media_source = ast.get_source_segment(source, media)
        independent = media_source.split('if context.user_data.get("admin_state") == "ind_upload_collect":', 1)[1].split(
            'active_batch = context.user_data.get("episode_batch_collect")', 1
        )[0]
        self.assertNotIn("_find_episode_duplicate(", independent)
        self.assertNotIn("_normalize_episode_filename(file_name)", independent)
        self.assertIn("active=1 AND file_id IS NOT NULL", independent)
        self.assertIn("file_unique_id=?) OR (? IS NOT NULL AND file_id=?", independent)

    def test_existing_filename_only_duplicate_rows_are_recovered_when_slot_is_free(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("def _ind_upload_recover_stale_duplicates(session_id):", source)
        recovery = source.split("def _ind_upload_recover_stale_duplicates(session_id):", 1)[1].split(
            "def _ind_upload_status_data(session_id):", 1
        )[0]
        self.assertIn("status='duplicate'", recovery)
        self.assertIn("status='accepted'", recovery)
        self.assertIn("active=1 AND file_id IS NOT NULL AND episode_number=?", recovery)
        self.assertIn("_episode_filename_number(item[\"file_name\"])", recovery)
        self.assertIn("same_session_file", recovery)

    def test_inactive_legacy_rows_do_not_block_empty_episode_slots(self):
        source = SOURCE.read_text(encoding="utf-8")
        media = next(
            node for node in ast.parse(source).body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
        )
        media_source = ast.get_source_segment(source, media)
        independent = media_source.split('if context.user_data.get("admin_state") == "ind_upload_collect":', 1)[1].split(
            'active_batch = context.user_data.get("episode_batch_collect")', 1
        )[0]
        self.assertIn("active=1 AND file_id IS NOT NULL", independent)
        self.assertNotIn("file_name=?)", independent)

    def test_legacy_upload_routes_remain_present(self):
        source = SOURCE.read_text(encoding="utf-8")
        for marker in (
            "episode_batch_collect",
            "product_file",
            "episode_batch_start_all_",
            "episode_batch_resume_",
        ):
            self.assertIn(marker, source)


if __name__ == "__main__":
    unittest.main()
