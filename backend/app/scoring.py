"""Partner scoring.

Lower is better. The scorer is a pure function over plain dataclasses so the
allocation logic can be unit-tested and explained without a database.

Five signals, each normalised to 0..1 before weighting:

* distance    - how far the partner is from the pickup, capped at the radius
* load        - current active orders / capacity, so busy partners lose
* rating      - 1 - rating/5, so a 4.8 beats a 4.1 at equal distance
* acceptance  - 1 - accepted/offered, with a neutral prior until there is
                history (a brand new partner is not punished)
* fairness    - total assignments / busiest partner, so the same five partners
                do not take every order in a dense zone
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Weights:
    distance: float = 0.45
    load: float = 0.20
    rating: float = 0.15
    acceptance: float = 0.10
    fairness: float = 0.10

    def total(self) -> float:
        return (
            self.distance
            + self.load
            + self.rating
            + self.acceptance
            + self.fairness
        )


DEFAULT_WEIGHTS = Weights()
# Prior used until a partner has been offered enough work to have a rate.
ACCEPTANCE_PRIOR = 0.5


@dataclass(frozen=True)
class Candidate:
    partner_id: int
    distance_m: float
    rating: float
    active_orders: int
    capacity: int
    offered: int
    accepted: int
    total_assignments: int


def acceptance_rate(offered: int, accepted: int) -> float | None:
    if offered <= 0:
        return None
    return min(max(accepted / offered, 0.0), 1.0)


def components(
    candidate: Candidate,
    *,
    max_distance_m: float,
    busiest_assignments: int,
    weights: Weights = DEFAULT_WEIGHTS,
) -> dict[str, float]:
    """Normalised, weighted score components for one candidate."""
    distance = min(candidate.distance_m / max_distance_m, 1.0) if max_distance_m > 0 else 1.0
    load = min(candidate.active_orders / max(candidate.capacity, 1), 1.0)
    rating = 1.0 - min(max(candidate.rating / 5.0, 0.0), 1.0)
    rate = acceptance_rate(candidate.offered, candidate.accepted)
    acceptance = ACCEPTANCE_PRIOR if rate is None else 1.0 - rate
    fairness = (
        min(candidate.total_assignments / busiest_assignments, 1.0)
        if busiest_assignments > 0
        else 0.0
    )
    return {
        "distance": weights.distance * distance,
        "load": weights.load * load,
        "rating": weights.rating * rating,
        "acceptance": weights.acceptance * acceptance,
        "fairness": weights.fairness * fairness,
    }


def score(
    candidate: Candidate,
    *,
    max_distance_m: float,
    busiest_assignments: int,
    weights: Weights = DEFAULT_WEIGHTS,
) -> float:
    return sum(
        components(
            candidate,
            max_distance_m=max_distance_m,
            busiest_assignments=busiest_assignments,
            weights=weights,
        ).values()
    )


def rank(
    candidates: list[Candidate],
    *,
    max_distance_m: float,
    busiest_assignments: int,
    weights: Weights = DEFAULT_WEIGHTS,
) -> list[tuple[float, Candidate]]:
    scored = [
        (
            score(
                c,
                max_distance_m=max_distance_m,
                busiest_assignments=busiest_assignments,
                weights=weights,
            ),
            c,
        )
        for c in candidates
    ]
    scored.sort(key=lambda pair: (pair[0], pair[1].distance_m, pair[1].partner_id))
    return scored


def explain(
    candidate: Candidate,
    *,
    max_distance_m: float,
    busiest_assignments: int,
    weights: Weights = DEFAULT_WEIGHTS,
) -> dict[str, float]:
    """Score with its parts, for the API and for interview walkthroughs."""
    parts = components(
        candidate,
        max_distance_m=max_distance_m,
        busiest_assignments=busiest_assignments,
        weights=weights,
    )
    parts["total"] = sum(parts.values())
    return parts
