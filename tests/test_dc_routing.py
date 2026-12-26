from Backend.helper.dc_routing import rank_clients


def test_least_loaded_client_wins_within_matching_dc():
    ranked = rank_clients(
        candidates={0: object(), 1: object(), 2: object()},
        file_dc=2,
        client_dc_map={0: 2, 1: 2, 2: 4},
        work_loads={0: 8, 1: 1, 2: 0},
        client_failures={0: 0, 1: 0, 2: 0},
    )
    assert ranked[0] == 1
    assert ranked.index(2) > ranked.index(1)


def test_load_does_not_push_matching_dc_behind_nearby_dc():
    ranked = rank_clients(
        candidates={0: object(), 1: object()},
        file_dc=2,
        client_dc_map={0: 2, 1: 4},
        work_loads={0: 100, 1: 0},
        client_failures={0: 0, 1: 0},
    )
    assert ranked[0] == 0
