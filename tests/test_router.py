from __future__ import annotations

from gh_kanban_sync import router


def test_unknown_event_is_ignored(fake_ctx):
    calls = []
    outcome = router.handle_event(fake_ctx, "watch", {}, "d1")
    assert outcome.status == "ignored"
    assert outcome.handlers_run == 0
    assert calls == []


def test_same_delivery_is_duplicate_and_handler_runs_once(fake_ctx):
    calls = []

    def handler(ctx, payload):
        calls.append(payload)

    router.register("issues", handler)
    first = router.handle_event(fake_ctx, "issues", {"a": 1}, "same")
    second = router.handle_event(fake_ctx, "issues", {"a": 1}, "same")

    assert first.status == "handled"
    assert first.handlers_run == 1
    assert second.status == "duplicate"
    assert second.handlers_run == 0
    assert len(calls) == 1


def test_prefix_handler_catches_sub_events(fake_ctx):
    seen = []
    router.register_prefix("pull_request", lambda ctx, payload: seen.append("prefix"))
    outcome = router.handle_event(fake_ctx, "pull_request_review", {}, "d1")
    assert outcome.status == "handled"
    assert seen == ["prefix"]


def test_exact_handlers_run_before_prefix_handlers(fake_ctx):
    order = []
    router.register_prefix("pull_request", lambda ctx, payload: order.append("prefix"))
    router.register("pull_request", lambda ctx, payload: order.append("exact"))
    router.handle_event(fake_ctx, "pull_request", {}, "d1")
    assert order == ["exact", "prefix"]


def test_priority_descending_then_registration_order(fake_ctx):
    order = []

    def low(ctx, payload):
        order.append("low")

    def high(ctx, payload):
        order.append("high")

    def high_later(ctx, payload):
        order.append("high_later")

    router.register("issues", low, priority=0)
    router.register("issues", high, priority=10)
    router.register("issues", high_later, priority=10)

    router.handle_event(fake_ctx, "issues", {}, "d1")
    assert order == ["high", "high_later", "low"]


def test_skip_event_is_not_an_error_and_next_handler_runs(fake_ctx):
    order = []

    def skipper(ctx, payload):
        order.append("skip")
        raise router.SkipEvent()

    def second(ctx, payload):
        order.append("second")

    router.register("issues", skipper)
    router.register("issues", second)
    outcome = router.handle_event(fake_ctx, "issues", {}, "d1")

    assert outcome.status == "handled"
    assert outcome.errors == []
    assert outcome.handlers_run == 2
    assert order == ["skip", "second"]


def test_handler_error_is_captured_and_next_handler_runs(fake_ctx):
    order = []

    def broken(ctx, payload):
        order.append("broken")
        raise RuntimeError("kaboom")

    def second(ctx, payload):
        order.append("second")

    router.register("issues", broken)
    router.register("issues", second)
    outcome = router.handle_event(fake_ctx, "issues", {}, "d1")

    assert outcome.status == "error"
    assert outcome.handlers_run == 2
    assert len(outcome.errors) == 1
    assert "RuntimeError" in outcome.errors[0]
    assert order == ["broken", "second"]


def test_handle_event_never_raises(fake_ctx):
    def broken(ctx, payload):
        raise ValueError("no")

    router.register("issues", broken)
    outcome = router.handle_event(fake_ctx, "issues", {}, "d1")
    assert outcome.status == "error"


def test_registered_exposes_handlers(fake_ctx):
    def handler(ctx, payload):
        pass

    router.register("issues", handler)
    router.register_prefix("pull_request", handler)
    registered = router.registered()
    assert handler in registered["issues"]
    assert handler in registered["pull_request"]


# -- tail hooks -----------------------------------------------------------
def test_tail_runs_once_for_every_handled_event(fake_ctx):
    order = []
    router.register("pull_request", lambda ctx, payload: order.append("pr"))
    router.register("issues", lambda ctx, payload: order.append("issue"))
    router.register("check_run", lambda ctx, payload: order.append("check"))
    router.register_tail(lambda ctx, payload: order.append("tail"))

    for index, event in enumerate(("pull_request", "issues", "check_run")):
        outcome = router.handle_event(fake_ctx, event, {}, "tail-%d" % index)
        assert outcome.status == "handled"

    assert order == [
        "pr",
        "tail",
        "issue",
        "tail",
        "check",
        "tail",
    ]
    assert len(router.registered_tails()) == 1


def test_tail_does_not_run_for_duplicate_or_ignored_events(fake_ctx):
    calls = []
    router.register("issues", lambda ctx, payload: calls.append("handler"))
    router.register_tail(lambda ctx, payload: calls.append("tail"))

    first = router.handle_event(fake_ctx, "issues", {}, "same-tail")
    second = router.handle_event(fake_ctx, "issues", {}, "same-tail")
    ignored = router.handle_event(fake_ctx, "watch", {}, "unknown-tail")

    assert first.status == "handled"
    assert second.status == "duplicate"
    assert ignored.status == "ignored"
    assert calls == ["handler", "tail"]


def test_tail_error_is_recorded_not_raised(fake_ctx):
    def tail(ctx, payload):
        raise RuntimeError("tail exploded")

    ran = []
    router.register("issues", lambda ctx, payload: ran.append("handler"))
    router.register_tail(tail)
    router.register_tail(lambda ctx, payload: ran.append("second-tail"))

    outcome = router.handle_event(fake_ctx, "issues", {}, "tail-error")

    assert outcome.status == "error"
    assert outcome.handlers_run == 1
    assert len(outcome.errors) == 1
    assert "RuntimeError" in outcome.errors[0]
    assert "tail exploded" in outcome.errors[0]
    assert ran == ["handler", "second-tail"]
