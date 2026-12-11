"""Dashboard cached cards remain individually guarded by their current sources."""

from __future__ import annotations

from dataswarm.knowledge.engine.dashboard import db


def test_deleted_source_blocks_only_its_cached_card(monkeypatch):
    cards = {
        "removed": {"card_id": "removed", "title": "Old", "card_type": "chart",
                    "source_id": "deleted", "sql_query": "SELECT 1", "echarts_option": '{"series": []}'},
        "moved": {"card_id": "moved", "title": "Moved", "card_type": "chart",
                  "source_id": "moved", "binding_generation": 1,
                  "sql_query": "SELECT 3", "echarts_option": '{"series": []}'},
        "live": {"card_id": "live", "title": "Current", "card_type": "chart",
                 "source_id": "active", "sql_query": "SELECT 2", "echarts_option": '{"series": []}'},
    }
    monkeypatch.setattr(db, "get_dashboard", lambda dashboard_id: {"dashboard_id": dashboard_id, "name": "Board"})
    monkeypatch.setattr(db, "list_cards", lambda dashboard_id: list(cards.values()))
    monkeypatch.setattr(db, "get_card", lambda card_id: cards[card_id])

    def resolve(source_id):
        if source_id == "deleted":
            raise ValueError("source deleted")
        return "sqlite://live.db"

    monkeypatch.setattr(db, "_authorized_business_ref", resolve)
    monkeypatch.setattr(db, "_source_generation", lambda source_id: 2 if source_id == "moved" else 1)
    rendered = db.render_dashboard("board")
    assert rendered["cards"][0]["error"] == "source deleted"
    assert rendered["cards"][0]["echarts_option"] is None
    assert "readdressed" in rendered["cards"][1]["error"]
    assert rendered["cards"][1]["echarts_option"] is None
    assert rendered["cards"][2]["echarts_option"] == {"series": []}
