import pytest

from app.domain.state import State, Transition, transition


@pytest.mark.parametrize(
    ("state", "failures", "successes", "success", "expected"),
    [
        (State.UNKNOWN, 0, 0, False, Transition(State.DEGRADED, 1, 0)),
        (State.UNKNOWN, 0, 0, True, Transition(State.OK, 0, 1)),
        (State.OK, 0, 3, False, Transition(State.DEGRADED, 1, 0)),
        (State.OK, 0, 3, True, Transition(State.OK, 0, 4)),
        (State.DEGRADED, 0, 1, False, Transition(State.DEGRADED, 1, 0)),
        (State.DEGRADED, 1, 0, False, Transition(State.DOWN, 2, 0, open_incident=True)),
        (State.DEGRADED, 1, 0, True, Transition(State.DEGRADED, 0, 1)),
        (State.DEGRADED, 0, 1, True, Transition(State.OK, 0, 2)),
        (State.DOWN, 2, 0, False, Transition(State.DOWN, 3, 0)),
        (State.DOWN, 2, 0, True, Transition(State.DOWN, 0, 1)),
        (State.DOWN, 0, 1, False, Transition(State.DOWN, 1, 0)),
        (State.DOWN, 0, 1, True, Transition(State.OK, 0, 2, close_incident=True)),
    ],
)
def test_default_transitions(
    state: State, failures: int, successes: int, success: bool, expected: Transition
) -> None:
    assert transition(state, failures, successes, 2, 2, success) == expected


@pytest.mark.parametrize("fail_threshold", [1, 2, 3])
@pytest.mark.parametrize("recover_threshold", [1, 2, 3])
@pytest.mark.parametrize("initial_state", [State.UNKNOWN, State.OK])
def test_thresholds(fail_threshold: int, recover_threshold: int, initial_state: State) -> None:
    result = Transition(initial_state, 0, 0)
    for failures in range(1, fail_threshold + 1):
        result = transition(
            result.state,
            result.fail_streak,
            result.success_streak,
            fail_threshold,
            recover_threshold,
            False,
        )
        if failures == fail_threshold:
            assert result == Transition(State.DOWN, failures, 0, open_incident=True)
        else:
            assert result == Transition(State.DEGRADED, failures, 0)

    result = transition(
        result.state, result.fail_streak, 0, fail_threshold, recover_threshold, False
    )
    assert result == Transition(State.DOWN, fail_threshold + 1, 0)
    for successes in range(1, recover_threshold + 1):
        result = transition(
            result.state,
            result.fail_streak,
            result.success_streak,
            fail_threshold,
            recover_threshold,
            True,
        )
        if successes == recover_threshold:
            assert result == Transition(State.OK, 0, successes, close_incident=True)
        else:
            assert result == Transition(State.DOWN, 0, successes)

    assert transition(State.UNKNOWN, 0, 0, fail_threshold, recover_threshold, True) == Transition(
        State.OK, 0, 1
    )


@pytest.mark.parametrize(("fail_threshold", "recover_threshold"), [(2, 1), (3, 2), (2, 3)])
def test_degraded_recovery(fail_threshold: int, recover_threshold: int) -> None:
    result = Transition(State.DEGRADED, 1, 0)
    for successes in range(1, recover_threshold + 1):
        result = transition(
            result.state,
            result.fail_streak,
            result.success_streak,
            fail_threshold,
            recover_threshold,
            True,
        )
        expected = State.OK if successes == recover_threshold else State.DEGRADED
        assert result == Transition(expected, 0, successes)


@pytest.mark.parametrize("threshold", [2, 3])
def test_alternating_results(threshold: int) -> None:
    result = Transition(State.UNKNOWN, 0, 0)
    for success in [False, True] * 5:
        result = transition(
            result.state, result.fail_streak, result.success_streak, threshold, threshold, success
        )
        assert result == Transition(State.DEGRADED, int(not success), int(success))

    for successes in range(2, threshold + 1):
        result = transition(result.state, 0, result.success_streak, threshold, threshold, True)
        expected = State.OK if successes == threshold else State.DEGRADED
        assert result == Transition(expected, 0, successes)
