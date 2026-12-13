from pathlib import Path

import pytest

from paperloom.sources.pdf_download import download_with_curl
from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks


def test_503_switches_to_complete_pdf_without_mixing_bytes(tmp_path, monkeypatch):
    from contextlib import nullcontext
    monkeypatch.setattr("paperloom.sources.pdf_download.shared_rate_limit", lambda *a, **kw: nullcontext())
    monkeypatch.setattr("paperloom.sources.pdf_download.time.sleep", lambda _: pytest.fail("unexpected backoff"))
    payload = b"%PDF-" + b"x" * 11000
    commands = []

    class Process:
        def __init__(self, command, **kw):
            commands.append(command)
            self.returncode = 22 if len(commands) == 1 else 0
            response = "503 Unavailable" if self.returncode else f"200 OK\nContent-Length: {len(payload)}"
            Path(command[command.index("--dump-header")+1]).write_text(f"HTTP/2 {response}\n\n")
            Path(command[command.index("--output")+1]).write_bytes(b"error" if self.returncode else payload)

        def poll(self):
            return self.returncode

    monkeypatch.setattr("paperloom.sources.pdf_download.subprocess.Popen", Process)
    target = tmp_path / "paper.pdf"
    download_with_curl("https://arxiv.org/pdf/testv1", target, "testv1", 1)
    assert len(commands) == 2 and commands[0][-1] == commands[1][-1]
    assert "--range" in commands[0] and "--range" not in commands[1]
    assert target.read_bytes() == payload


@pytest.mark.parametrize("bad_response", [None, "offset", "length", "modified", "html", "retry"])
def test_curl_validates_ranges_and_preserves_destination(tmp_path, monkeypatch, bad_response):
    from contextlib import nullcontext
    monkeypatch.setattr("paperloom.sources.pdf_download.shared_rate_limit", lambda *_, **kwargs: nullcontext())
    monkeypatch.setattr("paperloom.sources.pdf_download.time.sleep", lambda _: None)
    payload = b"%PDF-1.7\n" + b"x" * (1024 * 1024 + 16384)
    destination = tmp_path / "paper.pdf"
    destination.write_bytes(b"existing complete PDF")
    calls = []

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            calls.append(command)
            assert command[1] == "--disable"
            assert command[command.index("--noproxy") + 1] == "*"
            start, end = map(int, command[command.index("--range") + 1].split("-"))
            if bad_response == "retry" and len(calls) == 2:
                self.returncode = 22
                return
            end = min(end, len(payload) - 1)
            body = payload[start:end + 1]
            modified = "Thu, 19 Mar 2026 00:24:48 GMT"
            range_start = start
            if start:
                if bad_response == "retry" and len(calls) == 3:
                    assert not any(item.startswith("If-Range:") for item in command)
                else:
                    assert command[command.index("--header", command.index("--header") + 1) + 1] == f"If-Range: {modified}"
                if bad_response == "offset":
                    range_start += 1
                elif bad_response == "length":
                    body = body[:-1]
                elif bad_response == "modified":
                    modified = "Fri, 20 Mar 2026 00:24:48 GMT"
            if bad_response == "html":
                body = b"<html>" + body[6:]
            Path(command[command.index("--output") + 1]).write_bytes(body)
            Path(command[command.index("--dump-header") + 1]).write_text(
                f"HTTP/1.1 206 Partial Content\nContent-Range: bytes {range_start}-{end}/{len(payload)}\n"
                f"Last-Modified: {modified}\n\n", encoding="ascii")

        def poll(self):
            return self.returncode

    monkeypatch.setattr("paperloom.sources.pdf_download.subprocess.Popen", Process)
    if bad_response and bad_response != "retry":
        with pytest.raises(RuntimeError, match="校验失败"):
            download_with_curl("https://arxiv.org/pdf/testv1", destination, "testv1", 0)
        assert destination.read_bytes() == b"existing complete PDF"
    else:
        download_with_curl("https://arxiv.org/pdf/testv1", destination, "testv1", 1)
        assert destination.read_bytes() == payload
        assert len(calls) == (3 if bad_response == "retry" else 2)
        if bad_response == "retry":
            assert calls[1][calls[1].index("--range") + 1] == calls[2][calls[2].index("--range") + 1]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["paper.pdf"]


@pytest.mark.parametrize("fallback", ["complete", "short", "partial", "html"])
def test_curl_restarts_from_zero_when_range_validator_changes(tmp_path, monkeypatch, fallback):
    from contextlib import nullcontext
    monkeypatch.setattr("paperloom.sources.pdf_download.shared_rate_limit", lambda *a, **kw: nullcontext())
    monkeypatch.setattr("paperloom.sources.pdf_download.time.sleep", lambda _: None)
    destination = tmp_path / "paper.pdf"
    destination.write_bytes(b"old")
    size = 1024 * 1024
    pdf = b"%PDF-1.7\n" + b"b" * (size + 10000) + b"\n%%EOF\n"
    calls = []

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            calls.append(command)
            assert command[-1] == "https://arxiv.org/pdf/testv2"
            if len(calls) <= 2:
                start = (len(calls) - 1) * size
                body = pdf[start:start + size].replace(b"b", b"a")
                headers = (f"206 Partial Content\nContent-Range: bytes {start}-{start+len(body)-1}/{len(pdf)}"
                           f"\nLast-Modified: stamp-{len(calls)}")
            else:
                assert "--range" not in command and not any(s.startswith("If-Range:") for s in command)
                body = pdf[:-5] if fallback == "short" else pdf
                if fallback == "html":
                    body = b"<html>" + pdf[6:]
                status = "206 Partial Content" if fallback == "partial" else "200 OK"
                headers = f"{status}\nContent-Length: {len(pdf)}\nLast-Modified: stamp-2"
            Path(command[command.index("--output") + 1]).write_bytes(body)
            Path(command[command.index("--dump-header") + 1]).write_text(f"HTTP/1.1 {headers}\n\n")

        def poll(self):
            return 0

    monkeypatch.setattr("paperloom.sources.pdf_download.subprocess.Popen", Process)
    if fallback == "complete":
        download_with_curl("https://arxiv.org/pdf/testv2", destination, "testv2", 1)
        assert destination.read_bytes() == pdf
    else:
        with pytest.raises(RuntimeError, match="校验失败"):
            download_with_curl("https://arxiv.org/pdf/testv2", destination, "testv2", 1)
        assert destination.read_bytes() == b"old"
    assert len(calls) == 3 and list(tmp_path.iterdir()) == [destination]


def test_curl_cancellation_terminates_process_and_cleans_files(tmp_path, monkeypatch):
    processes = []
    cancelled = [False]

    class Process:
        returncode = None
        terminated = False

        def __init__(self, command, **kwargs):
            processes.append(self)
            cancelled[0] = True

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = 1

        def wait(self, **kwargs):
            return self.returncode

    monkeypatch.setattr("paperloom.sources.pdf_download.subprocess.Popen", Process)
    hooks = TaskHooks(progress=lambda *_: None, warning=lambda *_: None, is_cancelled=lambda: cancelled[0])
    with bind_task_hooks(hooks), pytest.raises(TaskCancelled):
        download_with_curl("https://arxiv.org/pdf/testv1", tmp_path / "paper.pdf", "testv1", 0)
    assert processes[0].terminated
    assert list(tmp_path.iterdir()) == []


def test_arxiv_routes_only_pdf_to_optional_backend(tmp_path, monkeypatch):
    from paperloom.discovery.arxiv_client import ArxivClient
    calls = []
    monkeypatch.setenv("ARXIV_PDF_BACKEND", "curl-direct")
    monkeypatch.setattr("paperloom.sources.pdf_download.download_with_curl", lambda *args: calls.append(args))
    client = ArxivClient(max_retries=2)
    try:
        client._download_pdf("https://arxiv.org/pdf/testv1", tmp_path / "paper.pdf", "testv1")
        assert calls == [("https://arxiv.org/pdf/testv1", tmp_path / "paper.pdf", "testv1", 2)]
        assert client.client is not None
    finally:
        client.client.close()
