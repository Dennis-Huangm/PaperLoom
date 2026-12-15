import httpx
import pytest

from paperloom.runtime.webdav import WebDav, WebDavError
from tests.webdav_fakes import URL, FakeDav


def _client(fake: FakeDav, password="app-password") -> WebDav:
    return WebDav(URL, "reader@example.com", password, transport=fake.transport, sleep=lambda seconds: None)


def test_folders_with_non_ascii_names_are_created_and_read_back(tmp_path):
    fake = FakeDav()
    with _client(fake) as dav:
        dav.make_folders("论文 备份/packs")
        dav.make_folders("论文 备份/packs")
        dav.put_bytes("论文 备份/索引.json", b"{}")
        source = tmp_path / "pack.zip"
        source.write_bytes(b"x" * 300_000)
        dav.put_file("论文 备份/packs/a.zip", source)
        assert (dav.stat("论文 备份/packs/").name, dav.stat("论文 备份/packs/").folder) == ("packs", True)
        assert (dav.stat("论文 备份/packs/a.zip").folder, dav.stat("论文 备份/packs/a.zip").size) == (False, 300_000)
        assert dav.get_bytes("论文 备份/缺失.json", limit=10) is None
        target = tmp_path / "copy.zip"
        dav.download("论文 备份/packs/a.zip", target)
        assert target.read_bytes() == source.read_bytes()
        dav.delete("论文 备份/packs/a.zip")
        dav.delete("论文 备份/packs/a.zip")
        assert dav.stat("不存在/") is None
    assert fake.files == {"论文 备份/索引.json": b"{}"}
    assert ("MKCOL", "论文 备份/packs") in fake.log and fake.log.count(("MKCOL", "论文 备份/packs")) == 1


def test_server_errors_are_retried_but_a_rate_limit_or_rejected_login_is_not():
    fake = FakeDav()
    failures = iter([httpx.Response(502), httpx.Response(503, text="maintenance")])
    fake.intercept = lambda method, path: next(failures, None)
    with _client(fake) as dav:
        dav.put_bytes("a.json", b"1")
        assert dav.requests == 3 and fake.files["a.json"] == b"1"

    fake.intercept = lambda method, path: httpx.Response(
        503, text="Too many requests have been received recently.(ExceptionBlockedTemproralily)")
    with _client(fake) as dav, pytest.raises(WebDavError, match="每 30 分钟 600 次") as caught:
        dav.get_bytes("a.json", limit=10)
    assert caught.value.status == 503 and dav.requests == 1

    fake.intercept = None
    with _client(fake, password="wrong") as dav, pytest.raises(WebDavError, match="第三方应用管理"):
        dav.stat("a.json")
    assert dav.requests == 1


def test_an_oversized_file_is_refused():
    fake = FakeDav()
    fake.files["big.json"] = b"x" * 100
    with _client(fake) as dav, pytest.raises(WebDavError, match="超出预期大小"):
        dav.get_bytes("big.json", limit=10)
