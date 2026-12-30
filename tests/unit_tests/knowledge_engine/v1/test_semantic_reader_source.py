from dataswarm.knowledge.engine.release import reader


def test_current_rows_uses_live_loader_without_pin(monkeypatch) -> None:
    monkeypatch.setattr("dataswarm.knowledge.engine.release.context.current", lambda: None)
    assert reader.current_rows("metric_defs", lambda: [{"metric_key": "live"}]) == [{"metric_key": "live"}]


def test_current_rows_uses_release_rows_with_pin(monkeypatch) -> None:
    monkeypatch.setattr("dataswarm.knowledge.engine.release.context.current", lambda: ("ws-a", "rel-a"))
    monkeypatch.setattr(reader, "rows", lambda workspace, release, section: [{"metric_key": "release"}])
    assert reader.current_rows("metric_defs", lambda: [{"metric_key": "live"}]) == [{"metric_key": "release"}]
