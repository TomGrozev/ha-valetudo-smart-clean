"""Global and per-room blockers during a job."""

from dataclasses import replace

from core import apply_intent
from core.models import (
    CleanRooms,
    JobEnd,
    JobPhase,
    NotifyKind,
    ReturnHome,
    RoomStatus,
    SkipToday,
    StopCause,
    VacuumStatus,
)

from .harness import Sim, at, clean_commands, make_cfg, make_state, notifies


def _apply(sim: Sim, intent):
    result = apply_intent(sim.state, intent, sim.snapshot(), sim.cfg)
    sim.state = result.state
    sim.commands = result.commands
    return result.commands


def test_global_blocker_mid_job_returns_home_then_notifies_with_actions():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)

    blocked = sim.step(
        0, active_blockers={"binary_sensor.house_quiet": "House is quiet"}
    )
    assert any(isinstance(command, ReturnHome) for command in blocked)
    assert sim.state.job is not None
    assert sim.state.job.phase == JobPhase.RETURNING
    assert sim.state.job.stop == StopCause.BLOCKED
    assert sim.state.job.global_blocked is True
    assert all(room.attempts == 0 for room in sim.state.rooms.values())

    sim.step(0, vacuum=VacuumStatus.DOCKED)
    finished = sim.step(60)
    assert sim.state.job is None
    assert sim.state.last_result.end == JobEnd.INTERRUPTED
    assert sim.state.last_result.failed == ()
    assert sim.state.cooldown_until is not None
    assert sim.state.stats.stops == 1

    stopped = notifies(finished, NotifyKind.JOB_STOPPED)
    assert len(stopped) == 1
    actions = [action.action for action in stopped[0].actions]
    assert actions == [
        "VSC_CLEAN_NOW:kitchen,toilet",
        "VSC_SKIP:kitchen",
        "VSC_SKIP:toilet",
    ]
    assert stopped[0].actions[0].title == "Clean anyway"
    assert "House is quiet" in stopped[0].message


def test_room_blocker_on_non_current_room_defers_it_and_replans_after_current():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)

    commands = sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    job = sim.state.job
    assert job is not None
    assert job.dropped == []
    assert job.deferred == ["toilet"]
    assert job.dispatched == ("kitchen", "toilet", "study")
    assert job.replan_needed
    assert sim.state.rooms["toilet"].attempts == 0
    assert clean_commands(commands) == []

    # A momentary hallway reading is ignored while the robot is still out of
    # any known room; once it leaves the kitchen it redirects to the study.
    sim.step(20)
    assert clean_commands(sim.commands) == []
    commands = sim.step(0, position=None)
    job = sim.state.job
    assert job is not None
    assert job.done == []
    assert clean_commands(commands) == []
    commands = sim.step(0, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == []
    assert clean_commands(commands) == []
    commands = sim.step(15, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
    assert job.dispatched == ("study",)
    assert not job.replan_needed
    assert clean_commands(commands) == [CleanRooms(("study",))]


def test_blocked_current_room_below_threshold_is_deferred():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="toilet")
    sim.step(10)

    commands = sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    assert sim.state.job is not None
    assert sim.state.job.deferred == ["toilet"]
    assert sim.state.rooms["toilet"].last_cleaned is None
    assert clean_commands(commands) == [CleanRooms(("kitchen",))]
    assert sim.state.job.phase == JobPhase.RUNNING

    # An error in the kitchen ends the job and charges the kitchen; the
    # deferred toilet consumes no attempt.
    sim.step(0, vacuum=VacuumStatus.ERROR, error="Stuck", position="kitchen")
    assert sim.state.job is None
    assert sim.state.last_result.failed == ("kitchen",)
    assert sim.state.rooms["toilet"].attempts == 0


def test_blocked_room_over_threshold_when_robot_left_counts_done():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="toilet")
    sim.step(40)

    sim.step(
        0,
        position="kitchen",
        active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"},
    )
    job = sim.state.job
    assert job is not None
    assert job.done == ["toilet"]
    assert job.dropped == []
    assert job.deferred == []
    assert sim.state.rooms["toilet"].last_cleaned == sim.now
    assert sim.state.rooms["toilet"].attempts == 0


def _cfg_with_hard_toilet():
    cfg = make_cfg(("kitchen", "toilet"))
    rooms = tuple(
        replace(room, hard_blockers=("binary_sensor.child_sleeping",))
        if room.room_id == "toilet"
        else room
        for room in cfg.rooms
    )
    return replace(cfg, rooms=rooms)


def test_clean_when_occupied_does_not_bypass_hard_room_blocker():
    cfg = _cfg_with_hard_toilet()
    state = make_state(cfg, at(10, 0))
    state.clean_when_occupied = True
    sim = Sim(cfg, state, at(10, 0))
    sim.active_blockers = {"binary_sensor.child_sleeping": "Child sleeping"}

    assert clean_commands(sim.step(0)) == [CleanRooms(("kitchen",))]
    toilet = next(room for room in sim.view().rooms if room.room_id == "toilet")
    assert toilet.status == RoomStatus.WAITING
    assert toilet.reason == "Child sleeping"


def test_clean_when_occupied_does_not_bypass_global_blocker():
    cfg = make_cfg(("kitchen", "toilet"))
    state = make_state(cfg, at(10, 0))
    state.clean_when_occupied = True
    sim = Sim(cfg, state, at(10, 0))
    sim.active_blockers = {"binary_sensor.house_quiet": "House is quiet"}

    assert clean_commands(sim.step(0)) == []
    assert "blocked" in sim.view().failed_gates


def test_hard_room_blocker_mid_job_applies_with_clean_when_occupied():
    cfg = _cfg_with_hard_toilet()
    state = make_state(cfg, at(10, 0))
    state.clean_when_occupied = True
    sim = Sim(cfg, state, at(10, 0))
    assert clean_commands(sim.step(0)) == [CleanRooms(("kitchen", "toilet"))]
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)

    commands = sim.step(
        0, active_blockers={"binary_sensor.child_sleeping": "Child sleeping"}
    )
    assert sim.state.job is not None
    assert sim.state.job.deferred == ["toilet"]
    assert sim.state.job.replan_needed
    assert clean_commands(commands) == []

    sim.step(20)
    commands = sim.step(0, position=None)
    assert not any(isinstance(command, ReturnHome) for command in commands)
    commands = sim.step(0, position="toilet")
    assert not any(isinstance(command, ReturnHome) for command in commands)
    commands = sim.step(15, position="toilet")
    assert any(isinstance(command, ReturnHome) for command in commands)
    assert sim.state.job.stop == StopCause.BLOCKED
    assert sim.state.job.done == ["kitchen"]


def test_global_blocker_mid_job_applies_with_clean_when_occupied():
    cfg = make_cfg(("kitchen", "toilet"))
    state = make_state(cfg, at(10, 0))
    state.clean_when_occupied = True
    sim = Sim(cfg, state, at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")

    commands = sim.step(
        0, active_blockers={"binary_sensor.house_quiet": "House is quiet"}
    )
    assert any(isinstance(command, ReturnHome) for command in commands)
    assert sim.state.job.stop == StopCause.BLOCKED


def test_blocked_current_room_clears_but_other_room_goes_first_then_returns():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)

    commands = sim.step(
        0,
        active_blockers={
            "binary_sensor.kitchen_blocked": "Someone is in the kitchen"
        },
    )
    job = sim.state.job
    assert job is not None
    assert job.deferred == ["kitchen"]
    assert clean_commands(commands) == [CleanRooms(("toilet",))]

    # The kitchen frees up while the robot is on its way to the toilet. The
    # kitchen is queued at the back without restarting the toilet in progress.
    sim.step(0, active_blockers={})
    job = sim.state.job
    assert job is not None
    assert job.deferred == []
    assert job.rooms == ("toilet", "kitchen")
    assert clean_commands(sim.commands) == []

    sim.step(0, position="toilet")
    sim.step(40, position="toilet")
    commands = sim.step(0, vacuum=VacuumStatus.RETURNING, position=None)
    job = sim.state.job
    assert job is not None
    assert job.done == ["toilet"]
    assert clean_commands(commands) == [CleanRooms(("kitchen",))]


def test_room_freed_mid_job_rejoins_the_same_job():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)

    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    assert sim.state.job.deferred == ["toilet"]
    assert clean_commands(sim.commands) == []

    sim.step(20, active_blockers={})
    commands = sim.step(0, position=None)
    job = sim.state.job
    assert job is not None
    assert job.deferred == []
    assert job.dropped == []
    assert job.done == []
    assert not job.replan_needed
    assert clean_commands(commands) == []
    commands = sim.step(0, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == []
    assert clean_commands(commands) == []
    commands = sim.step(15, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
    assert clean_commands(commands) == []


def test_blocked_rooms_return_home_without_attempts_and_retry_when_clear():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(10)
    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    sim.step(20)
    commands = sim.step(0, position=None)
    assert not any(isinstance(command, ReturnHome) for command in commands)
    commands = sim.step(0, position="toilet")
    assert not any(isinstance(command, ReturnHome) for command in commands)
    commands = sim.step(15, position="toilet")
    assert any(isinstance(command, ReturnHome) for command in commands)
    assert sim.state.job.stop == StopCause.BLOCKED
    assert sim.state.job.done == ["kitchen"]

    sim.step(0, vacuum=VacuumStatus.RETURNING)
    sim.step(0, vacuum=VacuumStatus.DOCKED)
    sim.step(61)
    assert sim.state.job is None
    assert sim.state.last_result.end == JobEnd.INTERRUPTED
    assert sim.state.last_result.failed == ()
    assert sim.state.cooldown_until is None
    assert all(room.attempts == 0 for room in sim.state.rooms.values())

    commands = sim.step(121, active_blockers={})
    assert clean_commands(commands) == [CleanRooms(("toilet",))]


def test_dock_between_each_room_keeps_one_job():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    rooms = ("kitchen", "toilet", "study")
    assert clean_commands(sim.step(0)) == [CleanRooms(rooms)]
    job = sim.state.job
    assert job is not None
    job_id = job.job_id

    for index, room in enumerate(rooms):
        next_rooms = rooms[index + 1 :]
        sim.step(0, vacuum=VacuumStatus.CLEANING, position=room)
        sim.step(31)
        sim.step(0, vacuum=VacuumStatus.DOCKED, flag=None, position=None)
        assert sim.state.job is not None
        assert sim.state.job.job_id == job_id
        if next_rooms:
            commands = sim.step(601)
            assert clean_commands(commands) == [CleanRooms(next_rooms)]
            assert sim.state.job.done == list(rooms[: index + 1])
        else:
            sim.step(61)
            assert sim.state.job is None
            assert sim.state.last_result.end == JobEnd.COMPLETED
            assert sim.state.last_result.done == rooms
            assert sim.state.last_result.job_id == job_id
            assert all(room.attempts == 0 for room in sim.state.rooms.values())


def test_defer_clears_presence_so_a_revived_room_is_not_judged_done():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)
    assert sim.state.job.presence["kitchen"] >= 30

    sim.step(
        0,
        active_blockers={
            "binary_sensor.kitchen_blocked": "Someone is in the kitchen"
        },
    )
    job = sim.state.job
    assert job is not None
    assert job.deferred == ["kitchen"]
    assert "kitchen" not in job.presence
    assert clean_commands(sim.commands) == [CleanRooms(("toilet",))]

    sim.step(0, active_blockers={}, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.deferred == []
    assert job.rooms == ("toilet", "kitchen")

    sim.step(0, vacuum=VacuumStatus.DOCKED, position=None)
    job = sim.state.job
    assert job is not None
    assert job.done == []
    assert sim.state.rooms["kitchen"].last_cleaned is None


def test_replan_on_returning_redirects_to_remaining_room_immediately():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)
    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    assert sim.state.job.deferred == ["toilet"]

    # A resumable return can still carry on by itself.
    commands = sim.step(
        0,
        vacuum=VacuumStatus.RETURNING,
        flag="resumable",
        position=None,
    )
    assert clean_commands(commands) == []
    assert sim.state.job.replan_needed

    commands = sim.step(0, flag=None)
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
    assert clean_commands(commands) == [CleanRooms(("study",))]


def test_replan_at_dock_waits_end_settle_instead_of_dock_trip_wait():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)
    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    sim.step(0, vacuum=VacuumStatus.DOCKED, position=None)
    assert sim.state.job.replan_needed

    settle = cfg.end_settle.total_seconds()
    commands = sim.step(settle - 1)
    assert clean_commands(commands) == []
    commands = sim.step(1)
    assert clean_commands(commands) == [CleanRooms(("study",))]


def test_unavailable_snapshot_does_not_judge_room_done():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)

    sim.step(0, vacuum=VacuumStatus.UNAVAILABLE, position=None)
    job = sim.state.job
    assert job is not None
    assert job.done == []
    assert sim.state.rooms["kitchen"].last_cleaned is None


def test_momentary_known_room_exit_waits_for_confirmation_before_judging():
    cfg = make_cfg(("kitchen", "toilet"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)

    sim.step(0, position="toilet")
    assert sim.state.job.done == []
    sim.step(0, position="kitchen")
    assert sim.state.job.done == []

    sim.step(0, position="toilet")
    assert sim.state.job.done == []
    sim.step(14, position="toilet")
    assert sim.state.job.done == []
    sim.step(1, position="toilet")
    assert sim.state.job.done == ["kitchen"]
    assert sim.state.rooms["kitchen"].last_cleaned == sim.now


def test_direct_move_into_deferred_room_holds_replan_until_exit_confirmed():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)
    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    assert sim.state.job.deferred == ["toilet"]
    assert sim.state.job.replan_needed

    sim.step(0, position="toilet")
    assert sim.state.job.done == []
    assert clean_commands(sim.commands) == []
    commands = sim.step(15, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
    assert clean_commands(commands) == [CleanRooms(("study",))]


def test_direct_move_into_skipped_room_holds_replan_until_exit_confirmed():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="kitchen")
    sim.step(40)
    _apply(sim, SkipToday("toilet"))
    assert sim.state.job.dropped == ["toilet"]
    assert sim.state.job.replan_needed

    sim.step(0, position="toilet")
    assert sim.state.job.done == []
    assert clean_commands(sim.commands) == []
    commands = sim.step(15, position="toilet")
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
    assert clean_commands(commands) == [CleanRooms(("study",))]


def test_exit_tracking_is_per_room_even_after_leaving_a_deferred_room():
    cfg = make_cfg(("kitchen", "toilet", "study"))
    sim = Sim(cfg, make_state(cfg, at(10, 0)), at(10, 0))
    sim.step(0)
    sim.step(3, vacuum=VacuumStatus.CLEANING, position="toilet")
    sim.step(10)
    sim.step(
        0, active_blockers={"binary_sensor.toilet_blocked": "Someone is in the toilet"}
    )
    assert sim.state.job.deferred == ["toilet"]

    sim.step(0, position="kitchen")
    sim.step(40, position="kitchen")
    sim.step(0, position="study")
    sim.step(15, position="study")
    job = sim.state.job
    assert job is not None
    assert job.done == ["kitchen"]
