from dataswarm.knowledge.engine.release import archive, protocol


def test_v2_archive_round_trip_uses_content_addressed_release_id() -> None:
    document = protocol.new_document(terms=[{"term_id": "term_a", "name": "销售额"}])
    data = archive.package_release(document)
    unpacked = archive.unpack_release(data)
    assert unpacked["format_version"] == 2
    assert unpacked["release_id"] == document["release_id"]
    assert protocol.logical_digest(unpacked) == protocol.logical_digest(document)
