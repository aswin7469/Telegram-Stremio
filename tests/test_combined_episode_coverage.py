from Backend.helper.tv_coverage import combined_packs, pack_covers


def test_combined_episode_range_counts_toward_coverage():
    doc = {
        "seasons": [{
            "season_number": 0,
            "episodes": [{
                "episode_number": 1001,
                "telegram": [{"quality": "1080p E05-E08", "id": "range-pack"}],
            }],
        }]
    }

    packs = combined_packs(doc)

    assert pack_covers(packs.get(1), 4) is False
    assert all(pack_covers(packs.get(1), episode) for episode in range(5, 9))
    assert pack_covers(packs.get(1), 9) is False


def test_full_season_combined_file_counts_every_episode():
    doc = {
        "seasons": [{
            "season_number": 0,
            "episodes": [{
                "episode_number": 1002,
                "telegram": [{"quality": "1080p Full", "id": "full-pack"}],
            }],
        }]
    }

    packs = combined_packs(doc)

    assert all(pack_covers(packs.get(2), episode) for episode in (1, 5, 12, 24))


def test_combined_coverage_can_read_range_from_filename():
    doc = {
        "seasons": [{
            "season_number": 0,
            "episodes": [{
                "episode_number": 1003,
                "telegram": [{"quality": "1080p", "name": "Series S03E02-E04.mkv", "id": "legacy-pack"}],
            }],
        }]
    }

    packs = combined_packs(doc)

    assert pack_covers(packs.get(3), 2)
    assert pack_covers(packs.get(3), 4)
    assert not pack_covers(packs.get(3), 5)
