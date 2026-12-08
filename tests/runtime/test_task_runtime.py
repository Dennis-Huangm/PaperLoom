"""Task runtime progress span mapping and warning preservation."""
from paperloom.runtime.jobs.task_runtime import (
    TaskHooks,
    bind_task_hooks,
    task_progress,
    task_progress_span,
    task_subprogress,
    task_warning,
)


def test_task_progress_span_maps_subprogress_and_preserves_warning_components() -> None:
    events: list[tuple[str, int | None]] = []
    warnings: list[tuple[str, str]] = []
    hooks = TaskHooks(
        progress=lambda detail, pct: events.append((detail, pct)),
        warning=lambda component, msg: warnings.append((component, msg)),
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        task_subprogress("ignored outside span", 99)
        assert events == []
        with task_progress_span(20, 40):
            task_subprogress("step 1", 0)
            task_progress("indeterminate child detail", None)
            task_subprogress("step 2", 50)
            task_warning("LLM 摘要生成", "warning intact")
            task_subprogress("done", 100)

    assert events == [
        ("step 1", 20),
        ("indeterminate child detail", 20),
        ("step 2", 30),
        ("done", 40),
    ]
    assert warnings == [("LLM 摘要生成", "warning intact")]
