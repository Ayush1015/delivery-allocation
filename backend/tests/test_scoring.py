from app.scoring import Candidate, DEFAULT_WEIGHTS, acceptance_rate, components, rank, score


def cand(**kwargs) -> Candidate:
    base = dict(
        partner_id=1,
        distance_m=1000.0,
        rating=4.5,
        active_orders=0,
        capacity=1,
        offered=20,
        accepted=18,
        total_assignments=10,
    )
    base.update(kwargs)
    return Candidate(**base)


def test_closer_partner_wins_at_equal_everything_else():
    near = cand(partner_id=1, distance_m=500)
    far = cand(partner_id=2, distance_m=4000)
    ranked = rank([far, near], max_distance_m=5000, busiest_assignments=20)
    assert ranked[0][1].partner_id == 1


def test_overloaded_partner_loses_to_idle_one():
    busy = cand(partner_id=1, distance_m=600, active_orders=2, capacity=2)
    idle = cand(partner_id=2, distance_m=900, active_orders=0, capacity=2)
    ranked = rank([busy, idle], max_distance_m=5000, busiest_assignments=20)
    assert ranked[0][1].partner_id == 2


def test_low_acceptance_loses_at_equal_distance():
    reliable = cand(partner_id=1, offered=50, accepted=48)
    flaky = cand(partner_id=2, offered=50, accepted=10)
    ranked = rank([flaky, reliable], max_distance_m=5000, busiest_assignments=20)
    assert ranked[0][1].partner_id == 1


def test_fairness_pushes_work_to_less_loaded_partner():
    greedy = cand(partner_id=1, total_assignments=200, distance_m=800)
    quiet = cand(partner_id=2, total_assignments=1, distance_m=1000)
    ranked = rank([greedy, quiet], max_distance_m=5000, busiest_assignments=200)
    assert ranked[0][1].partner_id == 2


def test_distance_is_capped_at_radius():
    inside = components(cand(distance_m=5000), max_distance_m=5000, busiest_assignments=10)
    beyond = components(cand(distance_m=9000), max_distance_m=5000, busiest_assignments=10)
    assert inside["distance"] == beyond["distance"] == DEFAULT_WEIGHTS.distance


def test_unknown_acceptance_uses_neutral_prior():
    assert acceptance_rate(0, 0) is None
    new = cand(partner_id=1, offered=0, accepted=0)
    known_bad = cand(partner_id=2, offered=40, accepted=4)
    assert score(new, max_distance_m=5000, busiest_assignments=10) < score(
        known_bad, max_distance_m=5000, busiest_assignments=10
    )


def test_weights_sum_to_one():
    assert abs(DEFAULT_WEIGHTS.total() - 1.0) < 1e-9
