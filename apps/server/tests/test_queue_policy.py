"""Scheduling examples from docs/queue-cases.md."""

from uuid import UUID

from crat_server.queue_policy import Offer, best_offer, choose_category, priority_limit


def test_basic_job_leaves_specialized_equipment_free() -> None:
    basic = Offer(UUID(int=1), 4, frozenset(), 2)
    extended = Offer(UUID(int=2), 6, frozenset({"rdc2"}), 1)
    both = [extended, basic]
    assert best_offer(both, frozenset(), None) == basic
    assert best_offer(both, frozenset({"rdc2"}), None) == extended
    assert best_offer([extended], frozenset(), None) == extended
    assert best_offer([basic], frozenset({"rdc2"}), None) is None
    assert best_offer(both, frozenset(), basic.bench) == extended
    assert best_offer([basic], frozenset(), basic.bench) == basic


def test_two_benches_with_permanent_priority_demand() -> None:
    for quota in (1, 3):
        streak = [0, 0]
        remaining = 120
        rounds = 0
        priority = 0
        while remaining and rounds < 300:
            rounds += 1
            for bench in (0, 1):
                choice = choose_category({"DIAGNOSTIC", "TEST", "STUDENT"}, streak[bench], quota)
                if choice == "STUDENT":
                    remaining -= 1
                    streak[bench] = 0
                else:
                    assert choice == "DIAGNOSTIC"
                    priority += 1
                    streak[bench] += 1
        assert remaining == 0 and priority == 120 * quota
        assert rounds * 30 == (60 if quota == 1 else 120) * 60
    assert choose_category({"TEST", "STUDENT"}, 0, 1) == "TEST"
    assert choose_category({"TEST", "STUDENT"}, 1, 1) == "STUDENT"
    assert choose_category({"DIAGNOSTIC", "TEST"}, 100, 1) == "DIAGNOSTIC"
    assert choose_category(set(), 0, priority_limit()) is None
