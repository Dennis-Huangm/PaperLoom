"""The reading tool loop asks once more when the model's first turn comes back empty."""
from types import SimpleNamespace

from paperloom.reading.reading_model import run_reading
from paperloom.runtime.model_access.llm import TurnResult
from tests.model_fakes import ScriptedTurns


def test_reading_retries_an_initial_empty_answer_once() -> None:
    # A first-turn 0-token empty stop is asked once more and recovers.
    gateway = ScriptedTurns(TurnResult("", "", 0, [], "stop"), "恢复后的回答。")
    sources = SimpleNamespace(tools=[], images=False)
    text, limited = run_reading(
        gateway,
        [{"role": "user", "content": "解释核心思想"}],
        sources,
        lambda **_kw: None,
        lambda: None,
        max_tools=0,
        max_tokens=2000,
    )
    assert len(gateway.turns) == 2
    assert text == "恢复后的回答。"
    assert limited is False
