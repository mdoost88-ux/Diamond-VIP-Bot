"""Regression checks for deterministic episode ordering in VIP retry queues."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def retry_episode_query(function_name):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name
    )
    queries = []
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                sql = first.value
                if "vip_episode_deliveries" in sql:
                    queries.append(sql)
    if not queries:
        raise AssertionError(f"No episode retry query found in {function_name}")
    return queries


class VipRetryEpisodeOrderingTests(unittest.TestCase):
    def test_scheduled_retry_orders_episodes_by_user_series_and_episode_number(self):
        queries = retry_episode_query("retry_vip_deliveries")
        self.assertTrue(any("JOIN products p ON p.id=d.episode_id" in q for q in queries))
        self.assertTrue(any(
            "ORDER BY d.user_id,COALESCE(p.parent_id,0)" in q
            and "CAST(COALESCE(p.episode_number,0) AS INTEGER),p.id" in q
            for q in queries
        ))

    def test_manual_retry_orders_episodes_by_user_series_and_episode_number(self):
        queries = retry_episode_query("retry_all_failed")
        self.assertTrue(any("JOIN products p ON p.id=d.episode_id" in q for q in queries))
        self.assertTrue(any(
            "ORDER BY d.user_id,COALESCE(p.parent_id,0)" in q
            and "CAST(COALESCE(p.episode_number,0) AS INTEGER),p.id" in q
            for q in queries
        ))


if __name__ == "__main__":
    unittest.main()
