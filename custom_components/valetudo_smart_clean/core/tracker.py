"""Presence accounting, room judging during a job, and job lifecycle transitions."""

from __future__ import annotations

from .finalise import end_job
from .helpers import (
    EXIT_CONFIRM_SECONDS,
    dock_trip,
    global_blocker,
    is_due,
    judge_rooms,
    presence_threshold,
    remaining,
    room_blocker,
    room_cfg,
    room_done_emits,
    window_start_dt,
)
from .models import (
    CleanRooms,
    Command,
    Config,
    Job,
    JobEnd,
    JobOrigin,
    JobPhase,
    ReturnHome,
    Snapshot,
    State,
    StopCause,
    VacuumStatus,
)
from .planner import dispatch_commands


MAX_RETURN_HOME = 3
MAX_DOCK_CONTINUATIONS = 1


def _send_return_home(
    job: Job, snap: Snapshot, reason: str, commands: list[Command]
) -> None:
    job.return_home_sent_at = snap.now
    job.return_home_count += 1
    commands.append(ReturnHome(reason))


def _begin_return(
    job: Job,
    snap: Snapshot,
    reason: str,
    stop: StopCause,
    commands: list[Command],
) -> None:
    job.phase = JobPhase.RETURNING
    job.stop = stop
    job.stop_reason = reason
    _send_return_home(job, snap, reason, commands)


def credit_presence(state: State, snap: Snapshot, cfg: Config) -> None:
    job = state.job
    if job is None:
        return
    if (
        job.last_seen is not None
        and job.last_position is not None
        and job.last_position in state.rooms
        and job.last_position not in job.deferred
        and job.last_position not in job.dropped
        and job.last_vacuum == VacuumStatus.CLEANING
    ):
        delta = (snap.now - job.last_seen).total_seconds()
        if delta > 0:
            cap = cfg.max_presence_gap.total_seconds()
            job.presence[job.last_position] = (
                job.presence.get(job.last_position, 0.0) + min(delta, cap)
            )
    # Keep the last room seen while the robot is busy: completing or pausing
    # later must still know where it was. Docked/returning/offline positions
    # are ignored so a dock inside a room cannot block that room at job end.
    if snap.vacuum in (
        VacuumStatus.CLEANING,
        VacuumStatus.PAUSED,
        VacuumStatus.IDLE,
    ):
        job.last_position = snap.position
        current_room = (
            snap.position if snap.position in state.rooms else None
        )
        for room_id in state.rooms:
            if room_id == current_room:
                job.outside_since.pop(room_id, None)
            elif room_id not in job.outside_since:
                job.outside_since[room_id] = snap.now
    else:
        # An offline or docked snapshot says nothing about the robot leaving a
        # room, so start the exit clock fresh when busy observations resume.
        job.outside_since.clear()
    job.last_vacuum = snap.vacuum
    job.last_seen = snap.now


def judge_now(
    state: State,
    snap: Snapshot,
    cfg: Config,
    *,
    immediate_rooms: frozenset[str] = frozenset(),
) -> list[Command]:
    """Mark rooms the robot has left done; completing a room resets the dock
    continuation budget so every room can keep the same job going."""
    job = state.job
    if job is None or snap.vacuum == VacuumStatus.UNAVAILABLE:
        return []
    require_exit = snap.vacuum in (
        VacuumStatus.CLEANING,
        VacuumStatus.PAUSED,
        VacuumStatus.IDLE,
    )
    newly_done = judge_rooms(
        job,
        state,
        snap,
        cfg,
        require_exit=require_exit,
        immediate_rooms=immediate_rooms,
    )
    if newly_done:
        job.continuations = 0
    return room_done_emits(newly_done, snap.now)


def _clear_replan(job: Job) -> None:
    job.replan_needed = False
    job.replan_reason = None


def _mark_dropped(job: Job, room_ids: list[str], reason: str) -> bool:
    """Drop rooms the user skipped; they do not come back in this job."""
    drop = [
        room_id
        for room_id in room_ids
        if room_id in job.rooms
        and room_id not in job.done
        and room_id not in job.dropped
    ]
    if not drop:
        return False
    for room_id in drop:
        if room_id in job.deferred:
            job.deferred.remove(room_id)
    job.dropped.extend(drop)
    job.replan_needed = True
    job.replan_reason = reason
    return True


def _defer_rooms(job: Job, room_ids: list[str], reason: str) -> bool:
    """Set blocked rooms aside so the robot can clean the other rooms first
    and come back to them when the blocker clears."""
    defer = [
        room_id
        for room_id in room_ids
        if room_id in job.rooms
        and room_id not in job.done
        and room_id not in job.dropped
        and room_id not in job.deferred
    ]
    if not defer:
        return False
    for room_id in defer:
        job.presence.pop(room_id, None)
    job.deferred.extend(defer)
    job.replan_needed = True
    job.replan_reason = reason
    return True


def _revive_deferred(state: State, snap: Snapshot, cfg: Config) -> bool:
    """Return unblocked deferred rooms to the job at the back of the queue so
    the robot finishes its other rooms before coming back."""
    job = state.job
    assert job is not None
    if not job.deferred:
        return False
    today = snap.now.date()
    start = window_start_dt(snap.now, cfg)
    revived = False
    for room_id in list(job.deferred):
        room = room_cfg(cfg, room_id)
        if room is None:
            continue
        if job.origin == JobOrigin.AUTO and not is_due(
            state, room, cfg, today, start
        ):
            continue
        if room_blocker(cfg, snap, room_id, state.clean_when_occupied) is not None:
            continue
        job.deferred.remove(room_id)
        job.presence.pop(room_id, None)
        job.outside_since.pop(room_id, None)
        job.rooms = tuple(r for r in job.rooms if r != room_id) + (room_id,)
        revived = True
    if revived:
        if tuple(remaining(job)) != job.dispatched:
            job.replan_needed = True
        elif job.replan_needed and not job.deferred and not job.dropped:
            _clear_replan(job)
    return revived


def _flush_replan(state: State, snap: Snapshot, cfg: Config) -> list[Command]:
    """Send the changed room list once it is safe to do so.

    A robot cleaning a room that is still wanted is left alone: interrupting it
    and resending the list would restart that room. The new list goes out when
    the robot leaves the room or enters a blocked one.
    """
    job = state.job
    if job is None or not job.replan_needed:
        return []
    left = remaining(job)
    if not left:
        if not job.deferred and not job.dropped:
            _clear_replan(job)
            return []
        if not job.deferred and job.dropped:
            if snap.vacuum == VacuumStatus.UNAVAILABLE:
                return []
            if snap.vacuum in (VacuumStatus.DOCKED, VacuumStatus.RETURNING):
                _clear_replan(job)
                return []
            # Only skipped rooms are left; stop the robot without marking the
            # job as a blocker stop.
            commands: list[Command] = []
            reason = job.replan_reason or "Skipped by user"
            _clear_replan(job)
            job.phase = JobPhase.RETURNING
            job.stop = None
            job.stop_reason = reason
            _send_return_home(job, snap, reason, commands)
            return commands
    if snap.vacuum in (VacuumStatus.CLEANING, VacuumStatus.PAUSED, VacuumStatus.IDLE):
        current = snap.position
        if current is not None and current in left:
            return []
        if left and (current is None or current not in state.rooms):
            # One hallway reading can be a flicker; wait until the robot is
            # seen in another known room or reaches a dock/return boundary.
            return []
        for room_id in left:
            room_state = state.rooms.get(room_id)
            if room_state is None:
                continue
            if job.presence.get(room_id, 0.0) < presence_threshold(cfg, room_state):
                continue
            away_since = job.outside_since.get(room_id)
            if away_since is None or (
                snap.now - away_since
            ).total_seconds() < EXIT_CONFIRM_SECONDS:
                # The robot may still be in the finished room. Wait for the
                # exit to be confirmed before resending a list without it.
                return []
    if snap.vacuum in (VacuumStatus.DOCKED, VacuumStatus.UNAVAILABLE):
        if left:
            # The dock-trip path resends the remaining rooms once it settles.
            return []
        reason = job.replan_reason or "Room blocked"
        _clear_replan(job)
        job.phase = JobPhase.RETURNING
        job.stop = StopCause.BLOCKED
        job.stop_reason = reason
        return []
    commands: list[Command] = []
    if snap.vacuum == VacuumStatus.RETURNING:
        if not left:
            reason = job.replan_reason or "Room blocked"
            _clear_replan(job)
            job.phase = JobPhase.RETURNING
            job.stop = StopCause.BLOCKED
            job.stop_reason = reason
            return []
        if (snap.flag or "").lower() == "resumable":
            return []
        _clear_replan(job)
        job.dispatched = tuple(left)
        commands.append(CleanRooms(tuple(left)))
        return commands
    if left:
        _clear_replan(job)
        job.dispatched = tuple(left)
        commands.append(CleanRooms(tuple(left)))
        return commands
    reason = job.replan_reason or "Room blocked"
    _clear_replan(job)
    _begin_return(job, snap, reason, StopCause.BLOCKED, commands)
    return commands


def drop_rooms(
    state: State,
    snap: Snapshot,
    cfg: Config,
    room_ids: list[str],
    reason: str,
) -> list[Command]:
    """Drop user-skipped rooms and replan the rest."""
    job = state.job
    if job is None:
        return []
    commands = judge_now(state, snap, cfg)
    if _mark_dropped(job, room_ids, reason):
        commands.extend(_flush_replan(state, snap, cfg))
    return commands


def _remaining_blocked(state: State, snap: Snapshot, cfg: Config) -> list[str]:
    job = state.job
    assert job is not None
    return [
        room_id
        for room_id in remaining(job)
        if room_blocker(cfg, snap, room_id, state.clean_when_occupied) is not None
    ]


def advance(
    state: State, snap: Snapshot, cfg: Config
) -> tuple[list[Command], bool]:
    """Advance the current job. Returns commands and whether it ended this tick."""
    job = state.job
    if job is None:
        return [], False

    # An error is terminal whatever phase the job reached.
    if snap.vacuum == VacuumStatus.ERROR:
        job.error = snap.error or "Robot error"
        job.error_position = snap.position
        return end_job(state, snap, cfg, JobEnd.ERROR, reason=job.error), True

    if job.phase == JobPhase.DISPATCHED:
        if snap.vacuum == VacuumStatus.CLEANING:
            job.phase = JobPhase.RUNNING
        elif snap.vacuum == VacuumStatus.UNAVAILABLE:
            # Reconnects are not failed dispatches: start counting again when
            # the vacuum is next observed.
            job.dispatch_since = None
        else:
            if job.dispatch_since is None:
                job.dispatch_since = max(job.started_at, snap.vacuum_since)
            if snap.now - job.dispatch_since >= cfg.dispatch_timeout:
                return (
                    end_job(
                        state,
                        snap,
                        cfg,
                        JobEnd.DISPATCH_FAILED,
                        reason="Robot did not start cleaning",
                    ),
                    True,
                )

    commands: list[Command] = []
    managed = (
        job.origin in (JobOrigin.AUTO, JobOrigin.MANUAL)
        and not job.ignore_blockers
    )
    immediate: frozenset[str] = frozenset()
    if (
        job.phase == JobPhase.RUNNING
        and managed
        and snap.vacuum != VacuumStatus.UNAVAILABLE
        and global_blocker(cfg, snap) is None
    ):
        immediate = frozenset(_remaining_blocked(state, snap, cfg))
    if job.phase == JobPhase.RUNNING:
        commands.extend(
            judge_now(state, snap, cfg, immediate_rooms=immediate)
        )
    if job.phase == JobPhase.RUNNING and managed:
        blocker = global_blocker(cfg, snap)
        if blocker is not None:
            _begin_return(job, snap, blocker[1], StopCause.BLOCKED, commands)
            job.global_blocked = True
            return commands, False

        blocked = _remaining_blocked(state, snap, cfg)
        if blocked:
            reason = room_blocker(cfg, snap, blocked[0])
            assert reason is not None
            _defer_rooms(job, blocked, reason[1])
        _revive_deferred(state, snap, cfg)
    if job.phase == JobPhase.RUNNING and job.origin in (
        JobOrigin.AUTO,
        JobOrigin.MANUAL,
    ):
        commands.extend(_flush_replan(state, snap, cfg))
        if job.phase == JobPhase.RETURNING:
            return commands, False

    if (
        job.phase == JobPhase.RUNNING
        and snap.vacuum in (VacuumStatus.PAUSED, VacuumStatus.IDLE)
        and snap.now - snap.vacuum_since >= cfg.pause_timeout
    ):
        _begin_return(job, snap, "Paused too long", StopCause.PAUSE_TIMEOUT, commands)
        return commands, False

    resumable = (snap.flag or "").lower() == "resumable"
    settled = snap.now - snap.vacuum_since >= cfg.end_settle

    if job.phase == JobPhase.RUNNING:
        if (
            snap.vacuum == VacuumStatus.DOCKED
            and resumable
            and snap.now - snap.vacuum_since >= cfg.resume_timeout
        ):
            job.resume_expired = True
            job.stop_reason = "did not resume after recharging"
            return (
                end_job(
                    state,
                    snap,
                    cfg,
                    JobEnd.INTERRUPTED,
                    reason=job.stop_reason,
                ),
                True,
            )
        if dock_trip(job, snap):
            left = remaining(job)
            if left:
                # A bin trip or recharge: the job stays open. A robot that
                # resumes cleaning carries on in the same job; one that stays
                # docked gets the remaining rooms sent once.
                wait = cfg.end_settle if job.replan_needed else cfg.dock_trip_wait
                if not resumable and snap.now - snap.vacuum_since >= wait:
                    if (
                        job.continuations >= MAX_DOCK_CONTINUATIONS
                        and not job.replan_needed
                    ):
                        return (
                            end_job(state, snap, cfg, JobEnd.COMPLETED),
                            True,
                        )
                    sent = tuple(left)
                    job.dispatched = sent
                    _clear_replan(job)
                    job.continuations += 1
                    job.phase = JobPhase.DISPATCHED
                    job.dispatch_since = snap.now
                    commands.extend(dispatch_commands(snap, cfg, sent))
                return commands, False
        if (
            not resumable
            and snap.vacuum in (VacuumStatus.DOCKED, VacuumStatus.IDLE)
            and settled
        ):
            end = (
                JobEnd.INTERRUPTED
                if job.stop is not None or job.resume_expired
                else JobEnd.COMPLETED
            )
            return end_job(state, snap, cfg, end, reason=job.stop_reason), True

    if job.phase == JobPhase.RETURNING:
        if snap.vacuum in (VacuumStatus.CLEANING, VacuumStatus.PAUSED):
            last_sent = job.return_home_sent_at
            if last_sent is None or snap.now - last_sent >= cfg.dispatch_timeout:
                if job.return_home_count >= MAX_RETURN_HOME:
                    job.return_home_failed = True
                    return (
                        end_job(
                            state,
                            snap,
                            cfg,
                            JobEnd.INTERRUPTED,
                            reason="Willy did not go home; check it",
                        ),
                        True,
                    )
                reason = job.stop_reason or "Returning home"
                _send_return_home(job, snap, reason, commands)
        elif (
            snap.vacuum in (VacuumStatus.DOCKED, VacuumStatus.IDLE)
            and settled
        ):
            # Our own ReturnHome means the job is over; whatever the flag says,
            # a settled dock is the end.
            end = (
                JobEnd.INTERRUPTED
                if job.stop is not None or job.resume_expired
                else JobEnd.COMPLETED
            )
            return end_job(state, snap, cfg, end, reason=job.stop_reason), True
    return commands, False
