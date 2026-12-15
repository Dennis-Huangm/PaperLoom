"""Failure injection at overview boundaries, without a live provider."""
import json
from types import SimpleNamespace

import httpx
from openai import APIStatusError
import pytest

from paperloom.config import AppConfig
from paperloom.profiles.direction_overview import OverviewGenerator
from paperloom.profiles.overview_progress import overview_chat
from paperloom.profiles.overview_review import _paper_names, _targets, apply_review, review_overview
from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks
from tests.profiles.test_direction_overview import LiteratureAPI, direction
from tests.profiles.test_overview_evidence import Editor, generate
from tests.model_fakes import MockModel


def failure(code, **headers):
    response = httpx.Response(code, request=httpx.Request("POST", "https://example.invalid"), headers=headers)
    return APIStatusError("transient", response=response, body={})


def test_writing_recovery_reuses_search_selection_and_evidence_after_restart(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr("paperloom.profiles.overview_progress.time.sleep", slept.append)
    checkpoints = {}
    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: False, checkpoints.__setitem__)
    calls = []

    class Author(Editor):
        def chat(self, system, prompt, **kw):
            if not kw.get("json_mode"):
                calls.append(prompt)
                if len(calls) <= 4:
                    raise failure(502 if len(calls) % 2 else 503)
            elif "文献编辑" in system or "围绕研究主题" in prompt:
                assert not calls, "completed model stage was repeated"
            return super().chat(system, prompt, **kw)

    def forbidden(*args, **kwargs):
        pytest.fail("completed retrieval or extraction repeated")

    clients = SimpleNamespace(llm=Author(), arxiv=LiteratureAPI(),
                              parser=SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text="Original evidence. " * 120)),
                              conferences=SimpleNamespace(discover=lambda *_: ([], {})))
    profile = direction()
    with bind_task_hooks(hooks):
        service = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
        with pytest.raises(APIStatusError):
            service.generate(profile)
        assert len(calls) == 4 and sum(slept) == 45
        progress = checkpoints["overview_review"]
        assert progress["stage"] == "写作输入"
        assert service._resume_review(dict(profile, description="changed"), progress) is None
        assert service._resume_review(profile, dict(progress, digest="bad")) is None
        assert service._resume_review(profile, dict(progress, slot="../")) is None
        config = AppConfig()
        config.llm.overview_text_chars += 100
        assert OverviewGenerator(config, tmp_path, clients=clients)._resume_review(profile, progress) is None
        clients.arxiv = SimpleNamespace(download_version=forbidden)
        clients.parser.parse = forbidden
        service = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
        monkeypatch.setattr(service, "_collect", forbidden)
        monkeypatch.setattr("paperloom.profiles.direction_overview.writing_evidence", forbidden)
        result = service.generate(profile, resume=progress)
    assert len(calls) == 5 and len(set(calls)) == 1
    assert result.parent.name == progress["id"] and result.is_file()
    assert not list(result.parent.glob("progress-*.json"))


def test_resume_after_written_draft_replays_original_lookup_budget(tmp_path):
    checkpoints, requests = {}, []
    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: False, checkpoints.__setitem__)

    class Author(Editor):
        paused = False

        def chat(self, system, prompt, **kw):
            if "独立审查研究目标" in prompt and not self.paused:
                self.paused = True
                raise TaskCancelled()
            if "围绕研究主题" in prompt:
                return json.dumps({"actions": [{"tool": "id", "query": "2601.00001", "reason": "补查"}]})
            if not kw.get("json_mode"):
                requests.append(prompt)
            return super().chat(system, prompt, **kw)

    class Archive(LiteratureAPI):
        ids = []

        def get(self, aid):
            self.ids.append(aid)
            return super().get(aid)

    clients = SimpleNamespace(llm=Author(), arxiv=Archive(),
                              parser=SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text="Original paper. " * 120)),
                              conferences=SimpleNamespace(discover=lambda *_: ([], {})))
    with bind_task_hooks(hooks):
        generator = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
        with pytest.raises(TaskCancelled):
            generator.generate(direction())
        checkpoint = checkpoints["overview_review"]
        assert checkpoint["stage"] == "初稿"
        result = generator.generate(direction(), resume=checkpoint)
    saved = json.loads(result.with_name("sources.json").read_text("utf8"))
    assert len(requests) == clients.arxiv.ids.count("2601.00001") == 1
    assert saved["followup_usage"]["选材"] == 1


@pytest.mark.parametrize("exc", [failure(401), failure(503, **{"x-should-retry": "false"}),
                                  failure(429, **{"retry-after": "90"})])
def test_no_retries_on_permanent_error_or_cooldown(exc):
    calls = []

    def chat():
        calls.append(1)
        raise exc

    with pytest.raises(APIStatusError):
        overview_chat(MockModel(chat=lambda *_: chat()), "写作", "system", "user")
    assert len(calls) == 1


def test_cancel_during_connection_backoff(monkeypatch):
    sleeps = []
    monkeypatch.setattr("paperloom.profiles.overview_progress.time.sleep", sleeps.append)
    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: bool(sleeps))

    def chat():
        raise httpx.ReadError("connection lost")

    with bind_task_hooks(hooks), pytest.raises(TaskCancelled):
        overview_chat(MockModel(chat=lambda *_: chat()), "选材", "system", "user")
    assert sleeps == [.25]


def test_mixed_paragraph_split_and_guard_against_foreign_edit():
    line = "Alpha 微调后为 55.1。[1] Beta 的结果是 21.3。[2]"
    first = _targets(line, 1)
    second = _targets(line, 2)
    assert "21.3" not in first[1] and "55.1" not in second[1]
    edit = {"line": 1, "source": "1.1", "old": "21.3", "new": "55.9"}
    assert apply_review(line, first, {"1.1": "55.9"}, {"edits": [edit]})[0] == line


@pytest.mark.parametrize("line", [
    "| Alpha 55.1[1] | Beta 21.3[2] |",
    "Alpha 取得 55.1 分，而 Beta 取得 21.3 分[1][2]。",
])
def test_each_paper_can_only_edit_its_own_score(line):
    targets = _targets(line, 1, {"alpha": "1", "beta": "2"})
    assert "21.3" not in targets[1]
    edit = {"line": 1, "source": "1.1", "old": "21.3", "new": "55.9"}
    proof = {"1.1": "Alpha reached 55.9"}
    assert apply_review(line, targets, proof, {"edits": [edit]})[0] == line
    edit["old"] = "55.1"
    assert apply_review(line, targets, proof, {"edits": [edit]})[0] == line.replace("55.1", "55.9")


def test_reselection_without_new_evidence_keeps_draft_numbering(tmp_path):
    class Author(Editor):
        ids = ["2001.00001", "2501.00001"]
        selections = drafts = 0

        def chat(self, system, prompt, **kw):
            if "文献编辑" in system:
                self.selections += 1
                return json.dumps({"selected": self.ids if self.selections == 1 else self.ids[::-1], "followups": []})
            if "独立审查研究目标" in prompt and self.selections == 1:
                return ('{"checks":[{"target":"SVG","status":"待查"}],'
                        '"actions":[{"tool":"id","query":"2601.00001","reason":"查对照"}]}')
            if kw.get("json_mode"):
                return '{"actions":[]}'
            self.drafts += 1
            return "## 主要技术路线\n\n第一项研究控制点[1]，第二项考察编辑[2]。"

    author = Author()
    _, saved = generate(tmp_path, LiteratureAPI(), author,
                        SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text="Original paper. " * 120)))
    assert author.selections == 2 and author.drafts == 1
    assert [s["arxiv_id"] for s in saved["papers"]] == author.ids
    assert [s["arxiv_id"] for s in saved["writing_evidence"]] == author.ids


def test_review_format_retry_is_independent_of_service_backoff(monkeypatch):
    from paperloom.profiles.overview_review import _check_paper
    monkeypatch.setattr("paperloom.profiles.overview_progress.time.sleep", lambda *_: None)
    answers = iter([failure(503), "length", failure(502), "stop"])

    def complete(request):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text='{"edits":[]}', finish_reason=answer)

    line = "结果为 55.1[1]。"
    _, result = _check_paper(SimpleNamespace(complete=complete), line, {1: line}, {"1.1": "55.1"}, None)
    assert result["pending"] == [] and len(result["errors"]) == 3


def test_failed_plan_is_retried_on_explicit_resume(tmp_path, monkeypatch):
    from paperloom.profiles.overview_progress import OverviewProgress, OverviewSearch
    monkeypatch.setattr("paperloom.profiles.overview_progress.time.sleep", lambda *_: None)
    calls = []

    def plan(*args, **kwargs):
        calls.append(1)
        if len(calls) <= 3:
            raise failure(503)
        return '{"actions":[],"questions":["new"]}'

    config = AppConfig()
    clients = SimpleNamespace(llm=MockModel(chat=plan))
    checkpoints = {}
    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: False, checkpoints.__setitem__)
    with bind_task_hooks(hooks):
        progress = OverviewProgress(tmp_path, "same", config)
        search = OverviewSearch(config, clients, tmp_path, overview=True, progress=progress)
        assert search.plan("initial", {}) == {}
        progress.step("next", [], lambda: 1)
        state = json.loads((tmp_path / f"progress-{progress.slot}.json").read_text("utf8"))
        resumed = OverviewProgress(tmp_path, "same", config, state)
        search = OverviewSearch(config, clients, tmp_path, overview=True, progress=resumed)
        assert search.plan("initial", {}) == {"actions": [], "questions": ["new"]}
        assert len(calls) == 4


def test_joint_citation_preserves_subject_and_only_corrects_its_own_number():
    evidence = [{"number": 1, "arxiv_id": "a", "version": 1, "material": "fulltext", "title": "Alpha: Results"},
                {"number": 2, "arxiv_id": "b", "version": 1, "material": "fulltext",
                 "title": "Multi-View Relational Distillation", "abstract": "We present MVRD."}]
    line = "Alpha 使用 LoRA 微调。它取得 55.1 分。MVRD 得到 21.3 分。两项工作均值得关注。[1][2]"
    names = _paper_names(evidence)
    assert "55.1" in _targets(line, 1, names)[1] and "21.3" not in _targets(line, 1, names)[1]
    assert "55.1" not in _targets(line, 2, names)[1]
    calls = []

    def complete(request):
        payload = json.loads(request.user)
        key = next(iter(payload["原文"]))
        calls.append(key)
        assert ("21.3" if key == "1.1" else "55.9") not in payload["正文"]["1"]
        edit = {"line": 1, "source": key, "old": "55.1", "new": "55.9"}
        return SimpleNamespace(text=json.dumps({"edits": [edit] if key == "1.1" else []}), finish_reason="stop")

    docs = {("a", 1): "Alpha trained with LoRA. Alpha improved from 55.1 to 55.9.", ("b", 1): "MVRD score 21.3."}
    fixed, rec = review_overview(SimpleNamespace(complete=complete), line, evidence, docs)
    assert calls == ["1.1", "2.1"] and rec["status"] == "completed"
    assert fixed == line.replace("55.1", "55.9")
