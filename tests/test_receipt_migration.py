"""Regression test for additive product metadata migration in the receipt ledger."""
import ast
import sqlite3
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def run_receipt_product_migration(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    ensure_node = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "ensure_column"
    )
    ensure_ns = {"db": db}
    exec(compile(ast.Module(body=[ensure_node], type_ignores=[]), str(SOURCE), "exec"), ensure_ns)

    call_index = next(
        i for i, node in enumerate(tree.body)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "ensure_column"
        and len(node.value.args) >= 2
        and isinstance(node.value.args[0], ast.Constant)
        and node.value.args[0].value == "payment_receipts"
        and isinstance(node.value.args[1], ast.Constant)
        and node.value.args[1].value == "product_id"
    )
    update_node = next(
        node for node in tree.body[call_index + 1:]
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "db"
        and node.value.func.attr == "execute"
        and isinstance(node.value.args[0], ast.Constant)
        and "UPDATE payment_receipts" in node.value.args[0].value
    )
    namespace = dict(ensure_ns)
    exec(compile(ast.Module(body=[tree.body[call_index], update_node], type_ignores=[]),
                 str(SOURCE), "exec"), namespace)


class ReceiptProductMigrationTests(unittest.TestCase):
    def test_old_receipt_table_is_extended_and_backfilled_without_losing_rows(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                created TEXT NOT NULL
            );
            CREATE TABLE payment_receipts (
                order_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                receipt_file_id TEXT NOT NULL,
                receipt_type TEXT,
                created TEXT NOT NULL,
                status TEXT NOT NULL
            );
            INSERT INTO orders VALUES(11,7,-3,4500,'approved','2026-12-01T00:00:00+00:00');
            INSERT INTO payment_receipts VALUES(11,7,4500,'file-11','photo','2026-12-01T00:00:00+00:00','approved');
            INSERT INTO payment_receipts VALUES(12,8,6000,'file-12','document','2026-12-02T00:00:00+00:00','rejected');
        """)
        try:
            run_receipt_product_migration(db)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(payment_receipts)")}
            self.assertIn("product_id", columns)
            first = db.execute("SELECT product_id,receipt_file_id FROM payment_receipts WHERE order_id=11").fetchone()
            orphan = db.execute("SELECT product_id,receipt_file_id FROM payment_receipts WHERE order_id=12").fetchone()
            self.assertEqual(first["product_id"], -3)
            self.assertEqual(first["receipt_file_id"], "file-11")
            self.assertIsNone(orphan["product_id"])
            self.assertEqual(orphan["receipt_file_id"], "file-12")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0], 2)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
