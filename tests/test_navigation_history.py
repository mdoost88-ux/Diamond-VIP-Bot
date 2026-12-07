"""Regression guards for page-aware navigation history in main.py."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def navigation_assignments():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    callbacks = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
    )
    found = {}
    for node in ast.walk(callbacks):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "nav_prefixes", "nav_actions", "root_menu_actions"
                }:
                    if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == "set":
                        found[target.id] = set()
                    else:
                        found[target.id] = ast.literal_eval(node.value)
    return found


class NavigationHistoryTests(unittest.TestCase):
    def test_catalog_and_subscription_pages_are_real_history_pages(self):
        routes = navigation_assignments()
        self.assertTrue({"series", "my_subscription", "history", "vip_catalog"} <= routes["nav_actions"])
        self.assertEqual(routes["root_menu_actions"], set())
        self.assertNotIn("vip_pick_", routes["nav_prefixes"])

    def test_customer_series_catalog_is_a_root_not_a_back_loop(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('elif action == "series":', source)
        self.assertIn('context.user_data["nav_history"] = ["home"]', source)
        self.assertIn('context.user_data["current_page"] = "series"', source)

    def test_archive_return_links_reset_to_the_archive_root(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('elif action == "archive_series" and is_admin(uid):', source)
        self.assertIn('context.user_data["current_page"] = "archive_series"', source)
        self.assertIn('parent_page = "archive_admin" if context.user_data.get("current_page") == "archive_admin" else "admin"', source)

    def test_nested_admin_pages_participate_in_back_history(self):
        routes = navigation_assignments()
        self.assertTrue({
            "episode_renumber_menu", "series_status_review", "teaser_series", "add_series_new",
            "archive_search_results"
        } <= routes["nav_actions"])
        self.assertTrue({
            "episode_renumber_series_", "episode_renumber_pick_", "teaser_build_", "choose_series_",
            "episode_page_", "orders_page_", "receipt_page_"
        } <= set(routes["nav_prefixes"]))

    def test_renumber_choose_another_series_does_not_reopen_the_child_list(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('elif action == "episode_renumber_menu" and is_admin(uid):', source)
        self.assertIn('str(current_page).startswith(("episode_renumber_series_", "episode_renumber_pick_"))', source)
        self.assertIn('context.user_data["current_page"] = "episode_renumber_menu"', source)

    def test_receipt_filter_prompts_are_history_pages_but_clear_is_not(self):
        routes = navigation_assignments()
        self.assertTrue({
            "receipt_filter_customer", "receipt_filter_dates",
            "receipt_filter_amount", "receipt_filter_status"
        } <= routes["nav_actions"])
        self.assertFalse(any(
            prefix == "receipt_filter_" for prefix in routes["nav_prefixes"]
        ))

    def test_successful_filter_submission_collapses_the_temporary_prompt(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('history_stack[-1] == "receipt_archive"', source)
        self.assertIn('context.user_data["current_page"] = "receipt_archive"', source)
        self.assertIn('teaser_buttons.append([InlineKeyboardButton("🔙 بازگشت به آرشیو سریال‌ها", callback_data="archive_series")])', source)
        self.assertIn('if not history_stack or history_stack[-1] != expected_parent:', source)
        self.assertIn('leave action="back" so the common', source)
        self.assertIn('context.user_data["current_page"] = "archive_search_results"', source)
        self.assertIn('target_page = f"archive_open_{return_series_id}"', source)
        self.assertIn('history_stack[-1] == target_page', source)


if __name__ == "__main__":
    unittest.main()
