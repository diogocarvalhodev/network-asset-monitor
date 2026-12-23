from dataclasses import dataclass
from enum import StrEnum


class State(StrEnum):
    UNKNOWN = "unknown"
    OK = "ok"
    DEGRADED = "degraded"
    DOWN = "down"


@dataclass(frozen=True)
class Transition:
    state: State
    fail_streak: int
    success_streak: int
    open_incident: bool = False
    close_incident: bool = False


def transition(
    state: State,
    fail_streak: int,
    success_streak: int,
    fail_threshold: int,
    recover_threshold: int,
    success: bool,
) -> Transition:
    if not success:
        fail_streak += 1
        if state == State.DOWN:
            return Transition(State.DOWN, fail_streak, 0)
        if fail_streak >= fail_threshold:
            return Transition(State.DOWN, fail_streak, 0, open_incident=True)
        return Transition(State.DEGRADED, fail_streak, 0)

    success_streak += 1
    if state in (State.UNKNOWN, State.OK):
        return Transition(State.OK, 0, success_streak)
    if success_streak >= recover_threshold:
        return Transition(State.OK, 0, success_streak, close_incident=state == State.DOWN)
    return Transition(state, 0, success_streak)
