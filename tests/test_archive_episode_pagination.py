"""Regression tests for compact, in-place archive episode pagination."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class ArchiveEpisodePaginationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_archive_shows_more_than_ten_episode_slots_per_page(self):
        self.assertIn("episode_page_size = 15", self.source)
        self.assertIn("first_number = episode_page * episode_page_size + 1", self.source)
        self.assertIn("last_number = min(expected_max, first_number + episode_page_size - 1)", self.source)

    def test_previous_and_next_archive_pages_edit_the_existing_message(self):
        start = self.source.index('if action.startswith("archive_open_"):')
        end = self.source.index('if action.startswith("archive_editnumber_"):', start)
        archive = self.source[start:end]
        self.assertIn('callback_data=f"archive_open_{pid}_p{episode_page-1}"', archive)
        self.assertIn('callback_data=f"archive_open_{pid}_p{episode_page+1}"', archive)
        self.assertIn("await q.edit_message_text(", archive)
        self.assertIn("reply_markup=TelegramInlineKeyboardMarkup(inline_rows)", archive)

    def test_archive_page_turns_do_not_add_history_levels(self):
        callbacks = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('re.fullmatch(r"archive_open_(\\d+)_p(\\d+)", action)', body)
        self.assertIn("if archive_episode_page:", body)
        self.assertIn("is_pagination = True", body)
        self.assertIn('context.user_data["current_page"] = f"archive_open_{archive_episode_page.group(1)}"', body)

    def test_customer_episode_catalog_also_paginates_in_the_same_message(self):
        catalog = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "show_catalog"
        )
        body = ast.get_source_segment(self.source, catalog)
        self.assertIn('callback_data=f"view_episode_page_{int(parent_id)}_{page+1}"', body)
        self.assertIn('callback_data=f"episode_page_{parent_id}_{page+1}"', body)
        self.assertGreaterEqual(body.count("await query.edit_message_text(title, reply_markup="), 2)


if __name__ == "__main__":
    unittest.main()
