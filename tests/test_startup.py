"""Smoke-test importing the bot and running additive migrations on fresh/legacy SQLite DBs."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def import_bot_with_database(db_path):
    env = os.environ.copy()
    env.update({
        "DB_PATH": str(db_path),
        "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
        "ADMIN_ID": "9286109408",
        "CARD_NUMBER": "0000000000000000",
        "VIP_CHANNEL_ID": "",
    })
    script = """
import sqlite3
import main
db = main.db
receipt_columns = {row['name'] for row in db.execute('PRAGMA table_info(payment_receipts)')}
completion_columns = {row['name'] for row in db.execute('PRAGMA table_info(series_completion)')}
assert 'product_id' in receipt_columns
assert 'actual_episode_count' in completion_columns
assert db.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 0
app = main.build_application()
assert app.job_queue is not None
assert sum(len(group) for group in app.handlers.values()) >= 8
"""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )


class StartupSmokeTests(unittest.TestCase):
    def test_fresh_database_import_completes_all_schema_initialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = import_bot_with_database(Path(tmp) / "fresh.db")
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_legacy_vip_series_selections_gain_id_without_data_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy-vip.db"
            legacy = sqlite3.connect(path)
            legacy.executescript("""
                CREATE TABLE vip_series_selections (
                    user_id INTEGER NOT NULL,
                    series_id INTEGER NOT NULL,
                    selected_at TEXT NOT NULL,
                    subscription_end TEXT NOT NULL
                );
                INSERT INTO vip_series_selections(user_id,series_id,selected_at,subscription_end)
                    VALUES(17,29,'2026-11-01T10:00:00+00:00','2026-12-01T10:00:00+00:00');
            """)
            legacy.commit()
            legacy.close()

            first = import_bot_with_database(path)
            self.assertEqual(first.returncode, 0, first.stdout + "\\n" + first.stderr)

            # A second startup must leave the migrated row and generated ID intact.
            second = import_bot_with_database(path)
            self.assertEqual(second.returncode, 0, second.stdout + "\\n" + second.stderr)

            db = sqlite3.connect(path)
            columns = {row[1] for row in db.execute("PRAGMA table_info(vip_series_selections)")}
            self.assertIn("id", columns)
            row = db.execute(
                "SELECT id,user_id,series_id,period_id,selected_at,subscription_end "
                "FROM vip_series_selections"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertGreater(row[0], 0)
            self.assertEqual(row[1:], (
                17, 29, 0, "2026-11-01T10:00:00+00:00", "2026-12-01T10:00:00+00:00"
            ))
            db.close()

    def test_restart_recovery_reconciles_known_success_and_marks_ambiguous_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "interrupted.db"
            db = sqlite3.connect(path)
            old = "2026-12-08T10:00:00+00:00"
            db.executescript("""
                CREATE TABLE vip_episode_deliveries (
                    user_id INTEGER NOT NULL, episode_id INTEGER NOT NULL,
                    status TEXT NOT NULL, sent_at TEXT, error TEXT,
                    created_at TEXT NOT NULL, last_attempt_at TEXT,
                    PRIMARY KEY(user_id,episode_id)
                );
                CREATE TABLE delivery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL, access_type TEXT NOT NULL,
                    event_type TEXT NOT NULL, status TEXT NOT NULL,
                    telegram_message_id INTEGER, telegram_file_id TEXT,
                    error_text TEXT, attempted_at TEXT NOT NULL
                );
                CREATE TABLE content_delivery_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    sent_at TEXT NOT NULL, deleted_at TEXT, delete_error TEXT
                );
            """)
            db.executemany(
                "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at,last_attempt_at) "
                "VALUES(7,?,'sending',?,?)",
                [(101, old, old), (102, old, old)],
            )
            db.execute(
                "INSERT INTO delivery_attempts(user_id,product_id,access_type,event_type,status,attempted_at) "
                "VALUES(7,101,'purchase','old_send','sent',?)", (old,)
            )
            db.commit()
            db.close()

            result = import_bot_with_database(path)
            self.assertEqual(result.returncode, 0, result.stdout + "\\n" + result.stderr)

            db = sqlite3.connect(path)
            states = dict(db.execute(
                "SELECT episode_id,status FROM vip_episode_deliveries ORDER BY episode_id"
            ).fetchall())
            self.assertEqual(states, {101: "sent", 102: "unknown"})
            db.close()

    def test_legacy_receipt_and_completion_schemas_upgrade_without_data_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.db"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    product_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created TEXT NOT NULL,
                    receipt_file_id TEXT,
                    receipt_type TEXT
                );
                CREATE TABLE payment_receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL,
                    receipt_file_id TEXT NOT NULL,
                    receipt_type TEXT,
                    created TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE series_completion (
                    series_id INTEGER PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    completed_by INTEGER NOT NULL
                );
                INSERT INTO orders(id,user_id,product_id,amount,status,created,receipt_file_id,receipt_type)
                    VALUES(41,7,-3,4500,'approved','2026-12-01T00:00:00+00:00','receipt-41','photo');
                INSERT INTO payment_receipts(order_id,user_id,amount,receipt_file_id,receipt_type,created,status)
                    VALUES(41,7,4500,'receipt-41','photo','2026-12-01T00:00:00+00:00','approved');
            """)
            db.commit()
            db.close()

            env = os.environ.copy()
            env.update({
                "DB_PATH": str(path),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
            })
            script = """
import sqlite3
import main
db = main.db
receipt = db.execute('SELECT product_id,receipt_file_id FROM payment_receipts WHERE order_id=41').fetchone()
assert receipt['product_id'] == -3
assert receipt['receipt_file_id'] == 'receipt-41'
columns = {row['name'] for row in db.execute('PRAGMA table_info(series_completion)')}
assert 'actual_episode_count' in columns
assert db.execute('SELECT COUNT(*) FROM orders WHERE id=41').fetchone()[0] == 1
app = main.build_application()
assert app.job_queue is not None
"""
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    unittest.main()
