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
        self.assertNotIn("root_menu_actions", routes)
        self.assertNotIn("vip_pick_", routes["nav_prefixes"])

    def test_customer_series_catalog_is_a_root_not_a_back_loop(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('elif action == "series":', source)
        self.assertIn('context.user_data["nav_history"] = ["home"]', source)
        self.assertIn('context.user_data["current_page"] = "series"', source)

    def test_archive_return_links_reset_to_the_archive_root(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('elif action in ("archive_series", "archive_admin") and is_admin(uid):', source)
        self.assertIn('target_page = action', source)
        self.assertIn('context.user_data["current_page"] = target_page', source)
        self.assertIn('if target_page in history_stack:', source)
        self.assertIn('del history_stack[target_index:]', source)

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


    def test_series_price_and_multi_select_steps_have_real_back_destinations(self):
        routes = navigation_assignments()
        self.assertTrue({"seriesprice_", "pickprice_", "bulkprice_"} <= set(routes["nav_prefixes"]))
        self.assertIn("finish_price_selection", routes["nav_actions"])
        # Selecting multiple rows is an in-place operation, not a new page.
        self.assertNotIn("selectprice_", routes["nav_prefixes"])
        # Opening a batch queue is a child of the selected-series prompt.
        self.assertTrue({"episode_batch_count_", "episode_batch_resume_"} <= set(routes["nav_prefixes"]))

    def test_final_delete_confirmation_is_an_action_not_a_reopenable_page(self):
        routes = navigation_assignments()
        self.assertIn("delete_", routes["nav_prefixes"])
        self.assertNotIn("confirmdelete_", routes["nav_prefixes"])

    def test_back_from_price_prompt_preserves_multi_select_choices(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('def clear_transient_flow_state(context, preserve_keys=()):', source)
        self.assertIn('context.user_data.get("current_page") == "finish_price_selection"', source)
        self.assertIn('preserve = ("price_selection", "price_category")', source)
        self.assertIn('clear_transient_flow_state(context, preserve_keys=preserve)', source)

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


class VipMultiSeriesCatalogTests(unittest.TestCase):
    def test_vip_catalog_is_paginated_and_keeps_navigation_in_the_same_message(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "show_vip_series_choices"
        )
        body = ast.get_source_segment(source, node)
        self.assertIn("page_size = 12", body)
        self.assertIn('callback_data=f"vip_page_{page-1}"', body)
        self.assertIn('callback_data=f"vip_page_{page+1}"', body)
        self.assertIn("await message.edit_text(text, reply_markup=markup)", body)

    def test_vip_selection_is_committed_on_first_tap(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        catalog = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "show_vip_series_choices"
        )
        catalog_body = ast.get_source_segment(source, catalog)
        self.assertIn('callback = f"vip_toggle_{sid}"', catalog_body)
        self.assertIn("Each selection is committed immediately", catalog_body)
        self.assertIn("سهمیه همان لحظه کسر و انتخاب قطعی می‌شود", catalog_body)

        handler_start = source.index('    if action.startswith("vip_toggle_") or action.startswith("vip_pick_"):')
        handler_end = source.index('    if action in ("vip_confirm", "vip_cancel"):', handler_start)
        handler = source[handler_start:handler_end]
        self.assertIn('db.execute("BEGIN IMMEDIATE")', handler)
        self.assertIn("INSERT INTO vip_period_selections", handler)
        self.assertIn("db.commit()", handler)

    def test_vip_quota_report_includes_total_used_and_remaining(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("سهمیه این اشتراک:", source)
        self.assertIn("ثبت نهایی:", source)
        self.assertIn("باقی‌مانده:", source)

    def test_vip_selection_numbers_are_persisted_and_stable_across_pages(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('ORDER BY selected_at,rowid', source)
        self.assertIn('selected_order = {int(item["series_id"]): index + 1', source)
        self.assertIn('mark = f"🟦【{selected_order[sid]}】"', source)

    def test_prior_period_selection_is_marked_and_can_be_selected_again(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("def vip_previously_selected_series(user_id, current_period_id):", source)
        self.assertIn("WHERE user_id=? AND period_id<>?", source)
        self.assertIn("UNION", source)
        self.assertIn("FROM vip_series_selections", source)
        self.assertIn('mark = "🟨【↻】"', source)
        self.assertIn("قبلاً در اشتراک قبلی انتخاب شده", source)
        self.assertIn("انتخاب دوباره سریالی از اشتراک قبلی نیز یک سهمیه از اشتراک فعلی مصرف می‌کند", source)

    def test_customer_selection_and_admin_plan_toggle_use_distinct_callback_prefixes(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('callback = f"vip_toggle_{sid}"', source)
        self.assertIn('callback_data=f"vip_plan_toggle_{m}"', source)
        self.assertIn('if action.startswith("vip_plan_toggle_"):', source)
        self.assertNotIn('if action.startswith("vip_toggle_"):\n        if not is_admin(uid): return', source)




if __name__ == "__main__":
    unittest.main()
