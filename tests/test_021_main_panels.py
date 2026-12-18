"""Regression tests for the two-panel root navigation."""
import ast
import re
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class MainPanelNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_persistent_menu_actions_reuse_one_bot_message(self):
        helper = next(n for n in self.tree.body
                      if isinstance(n, ast.AsyncFunctionDef) and n.name == "_render_menu_message")
        helper_body = ast.get_source_segment(self.source, helper)
        self.assertIn('menu_message_id', helper_body)
        self.assertIn('_fallback_message', helper_body)
        self.assertIn('edit_message_text', helper_body)
        self.assertIn('send_message', helper_body)
        self.assertIn('delete_message', helper_body)
        self.assertIn('isinstance(markup, ReplyKeyboardMarkup)', helper_body)

        proxy = next(n for n in self.tree.body
                     if isinstance(n, ast.ClassDef) and n.name == "_MenuMessageProxy")
        proxy_body = ast.get_source_segment(self.source, proxy)
        self.assertIn('_render_menu_message', proxy_body)

        dispatch = next(n for n in self.tree.body
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == "dispatch_bottom_action")
        dispatch_body = ast.get_source_segment(self.source, dispatch)
        self.assertIn('_MenuMessageProxy(update.message, context)', dispatch_body)
        self.assertIn('edit_menu_text', dispatch_body)

        reset = next(n for n in self.tree.body
                     if isinstance(n, ast.FunctionDef) and n.name == "_clear_user_data_preserving_menu")
        reset_body = ast.get_source_segment(self.source, reset)
        self.assertIn('menu_message_id', reset_body)
        self.assertIn('context.user_data.clear()', reset_body)
        self.assertIn('_clear_user_data_preserving_menu(context)', self.source)

        start = next(n for n in self.tree.body
                     if isinstance(n, ast.AsyncFunctionDef) and n.name == "start")
        start_body = ast.get_source_segment(self.source, start)
        self.assertIn('previous_menu_message_id', start_body)
        self.assertIn('_render_menu_message(', start_body)

    def test_root_keyboard_exposes_only_user_panel_and_owner_admin_panel(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "persistent_home_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("پنل اصلی کاربران", body)
        self.assertIn('if admin:', body)
        self.assertIn("پنل مدیریت", body)
        self.assertNotIn("اشتراک VIP", body)
        self.assertNotIn("گزارش خرید", body)

    def test_user_panel_is_a_separate_callback_destination(self):
        self.assertIn('"👤 پنل اصلی کاربران": "user_panel"', self.source)
        self.assertIn('if action == "user_panel":', self.source)
        self.assertIn("reply_markup=persistent_main_keyboard(is_admin(uid))", self.source)

    def test_customer_panel_keeps_single_purchase_and_vip_separate(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('callback_data="series"', body)
        self.assertIn('callback_data="vip"', body)
        self.assertIn('callback_data="vip_catalog"', body)
        self.assertIn('callback_data="history"', body)
        self.assertIn("خرید تکی سریال", body)
        self.assertIn("خرید اشتراک VIP", body)
        self.assertIn("if admin:", body)
        self.assertIn("else:", body)
        self.assertNotIn('callback_data="admin"', body)
        self.assertNotIn('callback_data="home"', body)

    def test_admin_user_panel_shows_only_free_series_catalogue(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        body = ast.get_source_segment(self.source, node)
        admin_branch = body.split("if admin:", 1)[1].split("else:", 1)[0]
        customer_branch = body.split("else:", 1)[1]
        self.assertIn('callback_data="view_series"', admin_branch)
        for route in ("series", "vip", "vip_catalog", "history", "my_subscription"):
            self.assertNotIn(f'callback_data="{route}"', admin_branch)
        for route in ("series", "view_series", "vip", "vip_catalog", "history", "my_subscription"):
            self.assertIn(f'callback_data="{route}"', customer_branch)
        self.assertNotIn('callback_data="admin"', body)
        self.assertNotIn('callback_data="home"', body)

    def test_read_only_catalogue_is_moved_out_of_admin_series_management_section(self):
        section_start = self.source.index('"series": ("🎬 سریال‌ها و قسمت‌ها"')
        section_end = self.source.index('"delivery": ("📨 کنترل ارسال"', section_start)
        section = self.source[section_start:section_end]
        self.assertNotIn('("🗃 آرشیو سریال‌ها", "archive_series")', section)
        self.assertIn('callback_data="view_series"', self.source)
        self.assertIn('callback_data="series"', self.source)

    def test_admin_catalog_preview_is_separate_from_customer_delivery(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        product_start = body.index('if action.startswith("product_")')
        product_end = body.index('if action.startswith("buy_"):', product_start)
        product = body[product_start:product_end]
        self.assertIn('if is_admin(uid):', product)
        self.assertIn('await show_catalog(q, "view_episode", pid, 0)', product)
        self.assertIn('supports_streaming=True', product)
        self.assertIn('protect_content=False', product)
        self.assertIn('get_file(p["file_id"])', product)
        self.assertIn('download_to_memory(out=video_buffer)', product)
        self.assertIn('InputFile(video_buffer, filename=filename)', product)
        self.assertIn('document_fallback_sent = True', product)
        self.assertIn('if document_fallback_sent:', product)
        self.assertIn('if has_purchase_access(uid, parent) or has_vip_access(uid, parent):', product)
        self.assertIn('send_episode_delivery_round(', product)
        self.assertIn('not is_admin(uid) and not (has_purchase_access(uid, parent)', self.source)

    def test_persistent_customer_navigation_matches_customer_panel(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "persistent_main_keyboard")
        body = ast.get_source_segment(self.source, node)
        for label in ("خرید تکی سریال", "مشاهده سریال‌ها", "خرید اشتراک VIP",
                      "انتخاب سریال‌های VIP", "سفارش‌های من", "وضعیت اشتراک من"):
            self.assertIn(label, body)
        self.assertIn('"👁 مشاهده سریال‌ها": "view_series"', self.source)
        self.assertIn('"🔢 انتخاب سریال‌های VIP": "vip_catalog"', self.source)
        self.assertIn('if admin:', body)
        self.assertIn('footer.append(KeyboardButton("⚙️ پنل مدیریت"))', body)
        self.assertIn('footer.append(KeyboardButton("🔙 بازگشت"))', body)
        self.assertIn('rows.append(footer)', body)

    def test_read_only_series_viewer_is_present_and_separate(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('callback_data="view_series"', body)
        self.assertIn("مشاهده سریال‌ها", body)

        catalog = next(n for n in self.tree.body
                       if isinstance(n, ast.AsyncFunctionDef) and n.name == "show_catalog")
        catalog_body = ast.get_source_segment(self.source, catalog)
        self.assertIn('category == "view_series"', catalog_body)
        self.assertIn('category == "view_episode"', catalog_body)
        self.assertIn("page_size = 48", catalog_body)
        self.assertIn('callback_data=f"product_{int(row[\'id\'])}"', catalog_body)
        self.assertIn("has_purchase_access(uid, parent) or has_vip_access(uid, parent)", catalog_body)
        self.assertIn("view_episode_page_", self.source)

    def test_episode_number_menu_has_no_intermediate_view_or_download_buttons(self):
        catalog = next(n for n in self.tree.body
                       if isinstance(n, ast.AsyncFunctionDef) and n.name == "show_catalog")
        body = ast.get_source_segment(self.source, catalog)
        start = body.index('elif category == "view_episode":')
        end = body.index('elif category == "series":', start)
        viewer = body[start:end]
        self.assertIn("page_size = 48", viewer)
        self.assertIn('callback_data=f"product_{int(row[\'id\'])}"', viewer)
        self.assertNotIn('InlineKeyboardButton("مشاهده"', viewer)
        self.assertNotIn('InlineKeyboardButton("دریافت"', viewer)
        self.assertIn('callback_data="view_series"', viewer)
        self.assertNotIn('\\\\nصفحه', viewer)

        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        callback_body = ast.get_source_segment(self.source, callbacks)
        episode_start = callback_body.index('if p["category"] == "episode":')
        episode_end = callback_body.index('if action.startswith("buy_"):', episode_start)
        delivery = callback_body[episode_start:episode_end]
        self.assertIn("send_episode_delivery_round(", delivery)
        self.assertIn("claim_episode_delivery(", delivery)
        self.assertIn("finish_episode_delivery(", delivery)

    def test_series_management_does_not_offer_activate_or_deactivate(self):
        self.assertIn('("🗂 مدیریت سریال‌ها", "manage_products")', self.source)
        start = self.source.index('if action == "manage_products":')
        end = self.source.index('if action == "manage_delete":', start)
        listing = self.source[start:end]
        self.assertIn('callback_data=f"archive_open_', listing)
        self.assertNotIn("deactivate_", listing)
        self.assertNotIn("activate_", listing)
        self.assertIn('if action.startswith(("deactivate_", "activate_")):', self.source)

    def test_settings_menu_has_status_and_maintenance_submenu(self):
        admin = next(n for n in self.tree.body
                     if isinstance(n, ast.FunctionDef) and n.name == "admin_keyboard")
        admin_body = ast.get_source_segment(self.source, admin)
        self.assertIn('callback_data="admin_sec_settings"', admin_body)
        self.assertIn('"settings": ("⚙️ تنظیمات ربات"', self.source)
        self.assertIn('("ℹ️ وضعیت ربات", "admin_settings_status")', self.source)
        self.assertIn('("🛟 پشتیبان‌گیری و نگهداری", "admin_sec_maintenance")', self.source)
        self.assertIn('"maintenance": ("🛟 پشتیبان‌گیری و نگهداری"', self.source)
        self.assertIn('("🛟 ایجاد نسخه پشتیبان", "admin_backup")', self.source)
        self.assertIn('("♻️ بازیابی نسخه پشتیبان", "admin_restore_prompt")', self.source)
        self.assertIn('if action == "admin_settings_status":', self.source)
        self.assertIn('قیمت پلن‌های VIP و قیمت خرید تکی سریال‌ها', self.source)

    def test_persistent_admin_keyboard_has_no_empty_settings_entry(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "persistent_admin_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('KeyboardButton("📊 گزارش‌ها")', body)
        self.assertNotIn("تنظیمات", body)

    def test_add_episode_selector_uses_shared_bottom_navigation(self):
        start = self.source.index('if action == "add_episode":')
        end = self.source.index('if action.startswith("choose_series_"):', start)
        body = self.source[start:end]
        for label in ("🔙 بازگشت", "⚙️ پنل مدیریت", "🏠 منوی اصلی"):
            self.assertNotIn(f'InlineKeyboardButton("{label}"', body)
        self.assertIn("InlineKeyboardMarkup(buttons)", body)
        self.assertNotIn("navigation=False", body)

    def test_admin_pages_keep_back_admin_and_home_controls_at_bottom(self):
        persistent = next(n for n in self.tree.body
                          if isinstance(n, ast.FunctionDef) and n.name == "persistent_admin_keyboard")
        persistent_body = ast.get_source_segment(self.source, persistent)
        for label in ("🔙 بازگشت", "⚙️ پنل مدیریت", "🏠 منوی اصلی"):
            self.assertIn(f'KeyboardButton("{label}")', persistent_body)
        self.assertNotIn("تنظیمات", persistent_body)

        section_start = self.source.index('if action.startswith("admin_sec_")')
        section_end = self.source.index('if action.startswith(("admin_role_"', section_start)
        section_body = self.source[section_start:section_end]
        for label in ("🔙 بازگشت", "⚙️ پنل مدیریت", "🏠 منوی اصلی"):
            self.assertIn(f'InlineKeyboardButton("{label}"', section_body)
        self.assertIn('callback_data="back"', section_body)
        self.assertIn('callback_data="admin"', section_body)
        self.assertIn('callback_data="home"', section_body)
        self.assertIn('context.user_data["current_page"] = f"admin_sec_{section}"', section_body)
        self.assertNotIn('context.user_data["nav_history"] = ["home", "admin"]', section_body)

    def test_back_returns_to_the_current_menu_heading_not_always_admin(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('pagination_prefixes = (', body)
        self.assertIn('is_pagination = action.startswith(pagination_prefixes)', body)
        self.assertIn('if action.startswith("customer_history_"):', body)
        self.assertIn('is_pagination = int(action.rsplit("_", 1)[1]) > 0', body)
        self.assertIn('and not is_pagination', body)
        self.assertNotIn('history_stack.append("admin")', body)
        self.assertIn('context.user_data["current_page"] = f"admin_sec_{section}"', body)
        self.assertIn('if history_stack:', body)
        self.assertIn('action = history_stack.pop()', body)

    def test_owner_backup_and_staged_restore_are_wired(self):
        self.assertIn('if action == "admin_backup":', self.source)
        self.assertIn('db.backup(backup_db)', self.source)
        self.assertIn('PRAGMA integrity_check', self.source)
        self.assertIn('if action == "admin_restore_confirm":', self.source)
        self.assertIn('candidate.backup(db)', self.source)
        self.assertIn('safety_db.backup(db)', self.source)
        self.assertIn('awaiting_db_restore_upload', self.source)
        self.assertIn('pending_db_restore_path', self.source)

    def test_series_can_wait_for_continuation_without_being_completed(self):
        helper = self.source[self.source.index("def set_series_waiting("):
                              self.source.index("def unknown_series_for_review(")]
        self.assertIn("series_status", helper)
        self.assertIn("waiting", helper)
        self.assertIn("DELETE FROM series_completion", helper)

        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('action.startswith("series_set_waiting_")', body)
        self.assertIn("set_series_waiting(series_id, uid)", body)
        self.assertIn("در انتظار ادامه", body)

        archive_start = self.source.index('if product["category"] == "series":', self.source.index('if action.startswith("archive_open_")'))
        archive_end = self.source.index('if product["category"] == "episode":', archive_start)
        archive = self.source[archive_start:archive_end]
        self.assertIn('series_state == "waiting"', archive)
        self.assertIn('callback_data=f"series_set_waiting_{pid}"', archive)

    def test_new_episode_resumes_series_waiting_for_continuation(self):
        start = self.source.index("async def deliver_new_content_to_active_vips(")
        end = self.source.index("async def ", start + 20)
        delivery = self.source[start:end]
        self.assertIn('parent_status == "waiting"', delivery)
        self.assertIn("set_series_ongoing(int(parent_for_status[\"id\"]))", delivery)
        self.assertIn('parent_status == "ongoing"', delivery)

    def test_admin_authorization_is_primary_owner_only(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "is_admin")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("int(user_id) == int(ADMIN_ID)", body)
        self.assertNotIn("admin_role_for(user_id) is not None", body)

    def test_customer_panel_exposes_read_only_series_viewing_separately(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('callback_data="view_series"', body)
        self.assertIn("مشاهده سریال‌ها", body)
        self.assertIn('callback_data="series"', body)

    def test_read_only_catalog_uses_episode_number_callbacks_and_48_item_pages(self):
        start = self.source.index('async def show_catalog')
        end = self.source.index('\n\n', self.source.index('return', self.source.index('if category == "view_episode":', start)))
        body = self.source[start:start+3600]
        self.assertIn('page_size = 48', body)
        self.assertIn('callback_data=f"product_{int(row[\'id\'])}"', body)
        self.assertIn('بازگشت به فهرست سریال‌ها', body)

    def test_archive_detail_does_not_offer_series_deactivation(self):
        start = self.source.index('if action.startswith("archive_open_")')
        end = self.source.index('if action.startswith("archive_editnumber_")', start)
        body = self.source[start:end]
        self.assertNotIn("غیرفعال‌سازی", body)
        self.assertNotIn('callback_data=f"deactivate_', body)
        self.assertIn("جایگزینی فایل", self.source)

    def test_admin_panel_remains_owner_only(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('if action == "admin":', body)
        self.assertIn("if not is_admin(uid):", body)


    def test_admin_root_menu_is_compact_two_column_layout(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "admin_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('callback_data="admin_sec_customers"', body)
        self.assertIn('callback_data="admin_sec_finance"', body)
        self.assertIn('callback_data="admin_sec_series"', body)
        self.assertIn('callback_data="admin_sec_delivery"', body)
        self.assertIn('callback_data="admin_sec_reports"', body)
        self.assertIn('callback_data="admin_sec_buyer_requests"', body)
        self.assertIn('callback_data="admin_sec_settings"', body)
        self.assertEqual(body.count("InlineKeyboardButton("), 7)
        self.assertNotIn('callback_data="home"', body)
        self.assertNotIn("مدیریت مشتریان", body)
        self.assertNotIn("گزارش‌های مدیریتی", body)

    def test_series_catalog_menus_use_two_columns_to_reduce_height(self):
        self.assertGreaterEqual(self.source.count(
            "buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]"
        ), 2)
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "persistent_main_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("resize_keyboard=True", body)
        self.assertIn('KeyboardButton("🛒 خرید تکی سریال"), KeyboardButton("👁 مشاهده سریال‌ها")', body)


    def test_admin_section_menus_use_compact_two_column_pages(self):
        self.assertIn("page_size = 4", self.source)
        self.assertIn("visible_entries[i:i + 2]", self.source)
        self.assertIn('InlineKeyboardButton("🔙 بازگشت", callback_data="back")', self.source)
        self.assertIn('InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")', self.source)
        self.assertNotIn("حداکثر دو گزینه عملیاتی در هر صفحه", self.source)
        for short_label in ("🔎 پرونده مشتری", "🗂 مدیریت سریال‌ها",
                            "⚠️ صف ارسال‌های ناموفق", "🛟 پشتیبان‌گیری"):
            self.assertIn(short_label, self.source)


    def test_admin_section_pagination_back_returns_to_page_one_of_same_section(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('if current_page.startswith("admin_section_page_"):', body)
        self.assertIn('action = f"admin_sec_{section_name}"', body)
        self.assertIn('elif action.startswith("admin_section_page_"):', body)
        self.assertIn('context.user_data["current_page"] = action', body)
        section_start = body.index('if action.startswith("admin_sec_") or action.startswith("admin_section_page_"):')
        section_end = body.index('if action.startswith(("admin_role_"', section_start)
        section = body[section_start:section_end]
        self.assertIn('if action.startswith("admin_section_page_"):', section)
        self.assertIn('context.user_data["current_page"] = f"admin_sec_{section}"', section)

    def test_pagination_does_not_add_back_history_levels(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('pagination_prefixes = (', body)
        for prefix in ("admin_section_page_", "episode_page_", "orders_page_",
                       "receipt_page_", "history_page_", "vip_history_page_"):
            self.assertIn(f'"{prefix}"', body)
        self.assertIn('is_pagination = action.startswith(pagination_prefixes)', body)
        self.assertIn('if action.startswith("customer_history_"):', body)
        self.assertIn('is_pagination = int(action.rsplit("_", 1)[1]) > 0', body)
        self.assertIn('and not is_pagination', body)
        self.assertIn('"vip_migration_review_user_"', body)

    def test_receipt_delete_and_delivery_retry_are_navigation_pages(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        nav_start = body.index("nav_prefixes = (")
        nav_end = body.index("nav_actions = {", nav_start)
        nav = body[nav_start:nav_end]
        self.assertIn('"receipt_delete_"', nav)
        self.assertIn('"retry_delivery_attempt_"', nav)

    def test_delete_retry_and_receipt_confirmation_back_to_their_menu_headings(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('"receipt_delete_", "retry_delivery_attempt_"', body)
        self.assertIn('("manage_delete", ("delete_",))', body)
        self.assertIn('("failed_deliveries", ("retry_delivery_attempt_",))', body)
        self.assertIn('("receipt_archive", ("receipt_delete_",))', body)
        self.assertIn('("admin_sec_series", ("add_episode",', body)
        self.assertIn('("admin_sec_finance", ("prices",', body)
        self.assertIn('action = history_stack.pop()', body)

    def test_new_series_wizard_back_returns_to_its_entry_menu(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        for route in ("series_name_prompt", "series_episode_count_prompt",
                      "series_price_choice", "series_price_manual"):
            self.assertIn(f'"{route}"', body)
        self.assertIn('("add_series_new", ("series_name_prompt", "series_episode_count_prompt", "series_price_choice", "series_price_manual"))', body)
        self.assertIn('if is_admin(uid) and inferred_heading:', body)
        self.assertIn('action = inferred_heading', body)
        self.assertIn('action = history_stack.pop()', body)

    def test_back_consumes_exactly_one_history_level_before_fallback(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        start = body.index('if is_back:')
        end = body.index('elif action == "admin" and is_admin(uid):', start)
        back = body[start:end]
        self.assertIn('elif history_stack:', back)
        self.assertIn('action = history_stack.pop()', back)
        self.assertNotIn('back_anchor_prefixes', back)
        self.assertNotIn('del history_stack[anchor_index:]', back)
        self.assertIn('if current_page.startswith("admin_section_page_"):', back)
        self.assertIn('if is_admin(uid) and current_page == "admin":', back)
        self.assertIn('else:\n                action = "home"', back)


    def test_series_catalog_detail_is_one_navigation_level_after_series_list(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('"viewseries_"', body)
        self.assertIn('if (action in nav_actions or action.startswith(nav_prefixes)', body)
        self.assertIn('history_stack.append(current_page)', body)

    def test_series_status_detail_pages_are_recorded_for_single_step_back(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('"archive_"', body)
        self.assertIn('"series_finish_"', body)
        self.assertIn('"series_reopen_"', body)
        self.assertIn('if (action in nav_actions or action.startswith(nav_prefixes)', body)
        self.assertIn('history_stack.append(current_page)', body)

    def test_back_fallback_infers_workflow_heading_before_admin_section(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('admin_heading_routes = (', body)
        self.assertIn('("add_episode", ("choose_series_", "episode_batch_"))', body)
        self.assertIn('("prices", ("vip_edit_", "vip_setprice_", "vip_plan_toggle_"))', body)
        self.assertIn('("vip_catalog", ("vip_toggle_",))', body)
        self.assertIn('("product_prices", ("seriesprice_", "bulkprice_", "pickprice_"))', body)
        self.assertIn('("pickprice_", ("finish_price_selection",))', body)
        self.assertIn('if is_admin(uid) and inferred_heading:', body)
        self.assertIn('action = inferred_heading', body)

    def test_back_fallback_infers_the_parent_admin_section(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('admin_parent_routes = (', body)
        self.assertIn('("admin_sec_series", ("add_episode", "add_series"', body)
        self.assertIn('("admin_sec_finance", ("prices", "product_prices"', body)
        self.assertIn('if is_admin(uid) and inferred_parent:', body)
        self.assertIn('action = inferred_parent', body)

    def test_explicit_return_links_trim_existing_history_instead_of_looping(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('if action in history_stack:', body)
        self.assertIn('target_index = len(history_stack) - 1 - history_stack[::-1].index(action)', body)
        self.assertIn('del history_stack[target_index:]', body)

    def test_admin_section_navigation_preserves_heading_as_back_target(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('elif action.startswith("admin_sec_") and is_admin(uid):', body)
        self.assertIn('target_index = len(history_stack) - 1 - history_stack[::-1].index(target_page)', body)
        self.assertIn('del history_stack[target_index:]', body)
        self.assertNotIn('admin_root_actions', body)

    def test_archive_navigation_keeps_the_real_parent_menu(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('elif action in ("archive_series", "archive_admin") and is_admin(uid):', body)
        self.assertIn('elif current_page and current_page != target_page:', body)
        self.assertNotIn('context.user_data["nav_history"] = ["admin"]', body)

    def test_episode_renumbering_back_returns_to_menu_heading(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        start = body.index('elif action == "episode_renumber_menu" and is_admin(uid):')
        end = body.index('else:', start)
        renumber_nav = body[start:end]
        self.assertIn('from_child = str(current_page).startswith(("episode_renumber_series_", "episode_renumber_pick_"))', renumber_nav)
        self.assertIn('history_stack.pop()', renumber_nav)
        menu_start = body.index('if action == "episode_renumber_menu":')
        menu_end = body.index('if action.startswith("episode_renumber_series_"):', menu_start)
        self.assertIn('callback_data="back"', body[menu_start:menu_end])

    def test_backup_back_returns_to_maintenance_heading(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('"admin_backup", "admin_restore_prompt"', body)
        self.assertIn('("admin_sec_maintenance", ("admin_backup", "admin_restore_prompt"))', body)
        self.assertIn('if is_admin(uid) and inferred_heading:', body)
        self.assertIn('if is_admin(uid) and inferred_parent:', body)

    def test_restore_cancel_returns_to_maintenance_and_cleans_staging(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        self.assertIn('"admin_restore_prompt"', body)
        self.assertIn('if current_before_back == "admin_restore_prompt":', body)
        self.assertIn('context.user_data.pop("awaiting_db_restore_upload", None)', body)
        self.assertIn('context.user_data.pop("pending_db_restore_path", None)', body)
        start = body.index('if action == "admin_restore_prompt":')
        end = body.index('if action == "admin_restore_confirm":', start)
        self.assertIn('callback_data="back"', body[start:end])

    def test_orders_and_failed_delivery_back_return_to_their_section(self):
        pending = self.source[self.source.index("async def render_pending_orders("):
                              self.source.index("# Episode identity helpers", self.source.index("async def render_pending_orders("))]
        self.assertIn('callback_data="back"', pending)
        self.assertNotIn('callback_data="admin"', pending)
        delivery = self.source[self.source.index("async def show_failed_deliveries("):
                               self.source.index("async def retry_all_failed(", self.source.index("async def show_failed_deliveries("))]
        self.assertIn('callback_data="back"', delivery)
        self.assertNotIn('callback_data="admin"', delivery)

    def test_series_pricing_back_uses_navigation_history(self):
        start = self.source.index('if action == "product_prices":')
        end = self.source.index('if action.startswith("seriesprice_"):', start)
        body = self.source[start:end]
        self.assertIn('callback_data="back"', body)
        self.assertNotIn('callback_data="admin_sec_series"', body)

    def test_archive_and_episode_selection_menus_are_compact(self):
        self.assertIn("buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]", self.source)
        self.assertIn("buttons = [episode_buttons[i:i + 4] for i in range(0, len(episode_buttons), 4)]", self.source)
        self.assertIn('InlineKeyboardButton("📺 " + str(r["name"])[:48]', self.source)
        self.assertNotIn('("📺 " if r["active"] else "⏸ ")', self.source)
        self.assertIn('callback_data=f"choose_series_{s[\'id\']}"', self.source)


    def test_archive_does_not_display_inactive_content_states(self):
        start = self.source.index('if action.startswith("archive_open_")')
        end = self.source.index('if action.startswith("archive_editnumber_")', start)
        archive = self.source[start:end]
        self.assertNotIn("وضعیت محتوا:", archive)
        self.assertNotIn("غیرفعال", archive)
        self.assertNotIn('ep_status += " | غیرفعال"', archive)
        self.assertIn('SELECT id,name FROM products WHERE category=\'series\' AND deleted_at IS NULL ORDER BY id DESC', self.source)

    def test_series_add_episode_selector_does_not_filter_active_flag(self):
        start = self.source.index('if action == "add_episode":')
        end = self.source.index('if action.startswith("choose_series_"):', start)
        selector = self.source[start:end]
        self.assertIn("category='series' AND deleted_at IS NULL", selector)
        self.assertNotIn("active=1", selector)

    def test_episode_filename_normalization_handles_persian_arabic_variants(self):
        start = self.source.index("def _normalize_episode_filename(")
        end = self.source.index("def _find_episode_duplicate", start)
        normalizer = self.source[start:end]
        for token in ('"ي": "ی"', '"ك": "ک"', '"ى": "ی"', "NFKD", "\\u200c"):
            self.assertIn(token, normalizer)


    def test_episode_file_replacement_is_admin_only_and_keeps_history(self):
        callback_start = self.source.index('if action.startswith("archive_replace_"):')
        callback_end = self.source.index('if action in ("add_movie", "add_series"', callback_start)
        callback = self.source[callback_start:callback_end]
        self.assertIn('category=\'episode\' AND deleted_at IS NULL', callback)
        self.assertIn('context.user_data["admin_state"] = "archive_replace_file"', callback)
        self.assertIn("فایل قبلی در سابقه نگهداری می‌شود", callback)

        upload_start = self.source.index('if context.user_data.get("admin_state") == "archive_replace_file":')
        upload_end = self.source.index('if context.user_data.get("admin_state") != "product_file":', upload_start)
        upload = self.source[upload_start:upload_end]
        self.assertIn("product_file_replacement_history", upload)
        self.assertIn("BEGIN IMMEDIATE", upload)
        self.assertIn("db.rollback()", upload)
        self.assertIn("db.commit()", upload)
        self.assertIn("archive_episode_file_replaced", upload)
        self.assertNotIn("deliver_new_content_to_active_vips", upload)
        self.assertIn("file_unique_id", upload)
        self.assertIn("file_name", upload)

    def test_replacement_history_schema_is_additive_and_indexed(self):
        start = self.source.index("CREATE TABLE IF NOT EXISTS product_file_replacement_history")
        end = self.source.index('ensure_column("payment_receipts"', start)
        schema = self.source[start:end]
        for field in ("old_file_id", "old_file_type", "old_file_unique_id",
                      "old_file_name", "old_source_chat_id", "old_source_message_id",
                      "replaced_by", "replaced_at"):
            self.assertIn(field, schema)
        self.assertIn("idx_file_replacement_product", schema)


    def test_archive_series_actions_are_grouped_compactly(self):
        start = self.source.index('if action.startswith("archive_open_"):')
        end = self.source.index('if action.startswith("archive_editnumber_")', start)
        archive = self.source[start:end]
        self.assertIn('InlineKeyboardButton("🔄 تازه‌سازی"', archive)
        self.assertIn('InlineKeyboardButton("✏️ تغییر نام"', archive)
        self.assertIn('InlineKeyboardButton("🗑 حذف سریال"', archive)
        self.assertIn('InlineKeyboardButton("🔄 جایگزینی فایل"', archive)
        self.assertIn('InlineKeyboardButton("🔄 جایگزینی"', archive)

    def test_vip_and_series_price_lists_use_two_columns(self):
        self.assertIn("buttons = [plan_buttons[i:i + 2] for i in range(0, len(plan_buttons), 2)]", self.source)
        self.assertIn("buttons = [price_buttons[i:i + 2] for i in range(0, len(price_buttons), 2)]", self.source)


    def test_single_episode_registration_rechecks_duplicate_atomically(self):
        start = self.source.index('if state == "episode_single_name":')
        end = self.source.index('if state == "episode_batch_count_input":', start)
        body = self.source[start:end]
        self.assertIn("BEGIN IMMEDIATE", body)
        self.assertIn("_find_episode_duplicate(", body)
        self.assertIn("این قسمت قبلاً در همین سریال ثبت شده است", body)
        self.assertIn("db.rollback()", body)
        self.assertIn("db.commit()", body)
        self.assertIn("INSERT INTO products", body)


    def test_bulk_episode_confirmation_rechecks_duplicates_inside_write_lock(self):
        start = self.source.index('if action == "episode_batch_confirm":')
        end = self.source.index('    # Navigation history stores only page-level actions', start)
        body = self.source[start:end]
        self.assertIn('db.execute("BEGIN IMMEDIATE")', body)
        self.assertIn("_find_episode_duplicate(", body)
        self.assertIn("exclude_session_id=state.get(\"session_id\")", body)
        self.assertIn("برای جلوگیری از ثبت تکراری", body)
        self.assertIn("db.rollback()", body)


    def test_repeated_vip_plan_tap_reuses_existing_pending_order(self):
        start = self.source.index('if action.startswith("plan_"):')
        end = self.source.index('if action == "my_subscription":', start)
        body = self.source[start:end]
        self.assertIn("SELECT id FROM orders WHERE user_id=? AND product_id=? AND status='pending'", body)
        self.assertIn("(uid, -months)", body)
        self.assertIn('context.user_data["waiting_receipt"] = int(pending["id"])', body)
        self.assertIn("سفارش تکراری ساخته نمی‌شود", body)
        self.assertLess(body.index("if pending:"), body.index('INSERT INTO orders'))


    def test_archive_search_finds_partial_series_and_episode_names(self):
        start = self.source.index('if action == "archive_search_results":')
        end = self.source.index('if action.startswith("archive_dups_confirm_")', start)
        body = self.source[start:end]
        self.assertIn("category IN ('series','episode')", body)
        self.assertIn("parent.name AS series_name", body)
        self.assertIn("def _search_key(value):", body)
        self.assertIn('value.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک")', body)
        self.assertIn('if needle in searchable:', body)
        self.assertIn('f"🎞 #{row[\'id\']}', body)
        self.assertIn("سریال یا قسمتی با نام", body)

    def test_archive_search_prompt_mentions_series_and_episodes(self):
        self.assertIn("نام کامل یا بخشی از نام سریال یا قسمت را بنویسید", self.source)


    def test_plain_message_text_removes_decorative_symbols_and_keeps_content(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "clean_user_message_text")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("U0001F000", body)
        self.assertIn("re.sub", body)
        self.assertIn("return text.strip()", body)

    def test_callback_pages_use_plain_message_text_for_edits_and_replies(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("clean_user_message_text(text)", body)
        self.assertIn("raw_q.edit_message_text", body)
        self.assertIn("raw_q.message.reply_text", body)


    def test_message_cleaner_normalizes_whitespace_and_preserves_useful_punctuation(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "clean_user_message_text")
        module = ast.Module(body=[node], type_ignores=[])
        namespace = {"re": re}
        exec(compile(module, "<message-cleaner>", "exec"), namespace)
        clean = namespace["clean_user_message_text"]
        self.assertEqual(
            "سریال ۱: قسمت ۲، قیمت ۱,۵۰۰ تومان! ← دریافت",
            clean("🎬 سریال ۱:   قسمت ۲، قیمت ۱,۵۰۰ تومان!   ← دریافت"),
        )
        self.assertEqual("خط اول\n\nخط دوم", clean("خط اول\n\n\nخط دوم"))


    def test_delivery_round_schema_persists_customer_and_admin_message_identity(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS delivery_rounds", self.source)
        self.assertIn("CREATE TABLE IF NOT EXISTS delivery_round_episodes", self.source)
        for field in ("last_customer_message_id", "admin_report_message_id",
                      "acknowledged_at", "customer_message_id", "error_text"):
            self.assertIn(field, self.source)

    def test_series_batch_uses_one_round_across_continue_pages(self):
        start = self.source.index("async def deliver_series_batch(")
        end = self.source.index("\n\ndef queue_vip_series_entry(", start)
        body = self.source[start:end]
        self.assertIn("create_delivery_round(", body)
        self.assertIn('callback_data=f"download_all_{int(series_id)}_{index}_{round_id}"', body)
        self.assertIn("finalize_delivery_round(", body)
        self.assertIn('callback_data=f"download_all_{int(series_id)}_{end_index}_{round_id}"', body)
        self.assertNotIn("delivery_ack_", body)
        self.assertNotIn('"✅ دریافت کردم"', body)
        self.assertIn('if delivery_status == "unknown":', body)
        self.assertIn("برای جلوگیری از ارسال تکراری", body)

    def test_final_acknowledgement_is_attached_only_to_last_media_message(self):
        start = self.source.index("async def finalize_delivery_round(")
        end = self.source.index("\n\nasync def acknowledge_delivery_round(", start)
        body = self.source[start:end]
        self.assertIn("last_customer_message_id", body)
        self.assertIn("episodes[-1][\"customer_message_id\"]", body)
        self.assertIn("delivery_round_ack_", body)
        self.assertIn("edit_message_reply_markup", body)
        self.assertIn("any(row[\"status\"] != \"sent\"", body)

    def test_round_acknowledgement_checks_customer_message_and_is_idempotent(self):
        start = self.source.index("async def acknowledge_delivery_round(")
        end = self.source.index("\n\ndef log_delivery_message(", start)
        body = self.source[start:end]
        self.assertIn('int(row["user_id"]) != int(user_id)', body)
        self.assertIn('message_chat_id', body)
        self.assertIn('row["last_customer_message_id"]', body)
        self.assertIn('row["status"] == "acknowledged"', body)
        self.assertIn('row["status"] != "awaiting_ack"', body)
        self.assertIn('updated.rowcount != 1', body)
        self.assertIn("refresh_delivery_round_admin_report", body)

    def test_admin_delivery_report_includes_telegram_identity_and_failure_details(self):
        start = self.source.index("async def refresh_delivery_round_admin_report(")
        end = self.source.index("\n\nasync def finalize_delivery_round(", start)
        body = self.source[start:end]
        for value in ("username", "user_id", "file_name", "error_text",
                      "source_chat_id", "source_message_id", "شناسه آرشیو",
                      "منتظر تأیید دریافت خریدار", "دریافت کامل توسط خریدار تأیید شد"):
            self.assertIn(value, body)
        self.assertIn("edit_message_text", body)
        self.assertIn("send_message", body)


    def test_failed_episode_retry_rejoins_original_delivery_round(self):
        start = self.source.index("async def send_episode_delivery_round(")
        end = self.source.index("\n\nasync def finalize_delivery_round(", start)
        body = self.source[start:end]
        self.assertIn("existing_round", body)
        self.assertIn("delivery_round_episodes", body)
        self.assertIn("r.status IN ('incomplete','sending')", body)
        self.assertIn("e.status IN ('failed','pending','unknown')", body)
        self.assertIn('access_type = str(existing_round["access_type"])', body)

    def test_permanent_purchase_uses_one_round_for_all_initial_episodes(self):
        start = self.source.index("async def deliver_purchased_product(")
        end = self.source.index("\n\nasync def deliver_series_batch(", start)
        body = self.source[start:end]
        self.assertIn("create_delivery_round(", body)
        self.assertIn("set_delivery_round_episode(", body)
        self.assertIn("await finalize_delivery_round(bot, round_id)", body)
        self.assertNotIn('callback_data=f"delivery_ack_', body)
        self.assertIn("status_message.edit_text", body)


    def test_admin_delivery_tracking_pages_list_recent_rounds_by_customer(self):
        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        start = body.index('if action in ("delivery_report_purchase", "delivery_report_vip"):')
        end = body.index('if action == "catalog_report":', start)
        report = body[start:end]
        for value in ("delivery_rounds", "series_name", "customer_name", "username",
                      "round_confirmed_count", "sent_count", "expected_count",
                      "آخرین نوبت‌های تحویل"):
            self.assertIn(value, report)


    def test_delivery_round_continuation_uses_frozen_episode_membership(self):
        start = self.source.index("async def deliver_series_batch(")
        end = self.source.index("\n\ndef queue_vip_series_entry(", start)
        body = self.source[start:end]
        self.assertIn("FROM delivery_round_episodes r", body)
        self.assertIn("JOIN products p ON p.id=r.episode_id", body)
        self.assertIn('len(round_episodes) != int(round_row["expected_count"])', body)


    def test_manager_navigation_footer_is_one_bottom_row_on_main_admin_and_archive_pages(self):
        for name in ("persistent_main_keyboard", "persistent_admin_keyboard", "persistent_back_only_keyboard", "archive_reply_keyboard"):
            node = next(n for n in self.tree.body
                        if isinstance(n, ast.FunctionDef) and n.name == name)
            body = ast.get_source_segment(self.source, node)
            self.assertIn('KeyboardButton("🏠 منوی اصلی")', body)
            self.assertIn('KeyboardButton("⚙️ پنل مدیریت")', body)
            self.assertIn('KeyboardButton("🔙 بازگشت")', body)
        main = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name == "persistent_main_keyboard")
        main_body = ast.get_source_segment(self.source, main)
        self.assertIn('footer.append(KeyboardButton("⚙️ پنل مدیریت"))', main_body)
        admin = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name == "persistent_admin_keyboard")
        admin_body = ast.get_source_segment(self.source, admin)
        self.assertIn('KeyboardButton("🏠 منوی اصلی"),\n        KeyboardButton("⚙️ پنل مدیریت"),\n        KeyboardButton("🔙 بازگشت")', admin_body)

    def test_panel_inline_menus_do_not_duplicate_bottom_navigation(self):
        main = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        main_body = ast.get_source_segment(self.source, main)
        self.assertNotIn('callback_data="home"', main_body)
        self.assertNotIn('callback_data="admin"', main_body)
        admin = next(n for n in self.tree.body if isinstance(n, ast.FunctionDef) and n.name == "admin_keyboard")
        admin_body = ast.get_source_segment(self.source, admin)
        self.assertNotIn('callback_data="home"', admin_body)

    def test_opening_customer_panel_installs_persistent_bottom_navigation(self):
        callbacks = next(n for n in self.tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        start = body.index('if action == "user_panel":')
        end = body.index('if action == "admin":', start)
        panel = body[start:end]
        self.assertIn("persistent_main_keyboard(is_admin(uid))", panel)
        # One message only: the panel text itself carries the bottom keyboard.
        self.assertNotIn("reply_text(", panel)


    def test_shared_markup_footer_is_a_single_row_and_admin_only_for_owner(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "InlineKeyboardMarkup")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('footer = [KeyboardButton("🏠 منوی اصلی")]', body)
        self.assertIn('_BOTTOM_NAV_ADMIN.get()', body)
        self.assertIn('footer.append(KeyboardButton("⚙️ پنل مدیریت"))', body)
        self.assertIn('footer.append(KeyboardButton("🔙 بازگشت"))', body)
        self.assertIn('keyboard_rows.append(footer)', body)
        self.assertIn('shared_labels = {"🔙 بازگشت", "🏠 منوی اصلی", "⚙️ پنل مدیریت", "🔙 پنل مدیریت"}', self.source)

    def test_bottom_navigation_context_is_set_for_callbacks_and_text_keyboard(self):
        self.assertIn('_BOTTOM_NAV_ADMIN.set(is_admin(update.effective_user.id))', self.source)
        self.assertIn('_BOTTOM_NAV_ADMIN = ContextVar("diamond_bottom_nav_admin", default=False)', self.source)


    def test_customer_text_menu_routes_to_customer_section_not_duplicate_stats_report(self):
        self.assertIn('"👥 مشتریان": "admin_sec_customers"', self.source)
        self.assertNotIn('"👥 مشتریان": "customers"', self.source)

        callbacks = next(n for n in self.tree.body
                         if isinstance(n, ast.AsyncFunctionDef) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, callbacks)
        start = body.index('"customers": ("👥 مشتریان"')
        end = body.index('"finance":', start)
        customer_section = body[start:end]
        for action in ("customer_lookup", "orders", "manage_subscriptions",
                       "manualsub", "vip_migration_review"):
            self.assertIn(f'"{action}"', customer_section)
        self.assertEqual(customer_section.count('("'), 6)  # title plus five submenu entries

        report_start = body.index('"reports": ("📊 گزارش‌ها"')
        report_end = body.index('"settings":', report_start)
        reports_section = body[report_start:report_end]
        self.assertIn('("👥 آمار مشتریان", "customers")', reports_section)


if __name__ == "__main__":
    unittest.main()
