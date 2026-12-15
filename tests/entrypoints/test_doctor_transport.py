import httpx
import pytest

from paperloom.cli import doctor


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    path.write_text('output_dir: run\n', encoding='utf-8')
    monkeypatch.setattr('paperloom.cli._has_module', lambda name: True)
    return path


@pytest.mark.parametrize('error', [
    ImportError('Using SOCKS proxy, but socksio is not installed'),
    ValueError('Unknown scheme for proxy URL socks://private-user:private-secret@example.test'),
])
def test_doctor_fails_when_network_client_cannot_initialize(config, monkeypatch, capsys, error):
    def broken_client(*args, **kwargs):
        raise error
    monkeypatch.setattr(httpx, 'Client', broken_client)
    assert doctor(config) == 1
    output = capsys.readouterr().out
    assert 'HTTP 客户端与代理配置' in output
    assert 'private-secret' not in output
    assert 'private-user' not in output
    if isinstance(error, ImportError):
        assert 'httpx[socks]' in output


def test_doctor_initializes_and_closes_transport_without_network(config, monkeypatch, capsys):
    closed = []
    real_close = httpx.Client.close
    def close(client):
        closed.append(True)
        return real_close(client)
    def unexpected_request(*args, **kwargs):
        pytest.fail('doctor must not make external requests')
    monkeypatch.setattr(httpx.Client, 'close', close)
    monkeypatch.setattr(httpx.Client, 'send', unexpected_request)
    assert doctor(config) == 0
    assert closed == [True]
    assert 'HTTP 客户端与代理配置' in capsys.readouterr().out


@pytest.fixture
def proxy_environment(monkeypatch):
    from paperloom.runtime import network_proxy
    for name in network_proxy.PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(network_proxy, '_inherited', None)


def test_command_line_applies_saved_proxy_before_running(config, proxy_environment, monkeypatch, capsys):
    import os
    from paperloom.cli import main
    config.write_text('output_dir: run\nnetwork:\n  proxy_enabled: true\n  proxy_url: socks5h://127.0.0.1:7891\n',
                      encoding='utf-8')
    with pytest.raises(SystemExit):
        main(['--config', str(config), 'doctor'])
    assert 'Proxy: socks5h://127.0.0.1:7891（设置）' in capsys.readouterr().out
    assert os.environ['HTTPS_PROXY'] == 'socks5h://127.0.0.1:7891'


def test_command_line_rejects_invalid_saved_proxy(config, proxy_environment):
    from paperloom.cli import main
    config.write_text('output_dir: run\nnetwork:\n  proxy_enabled: true\n  proxy_url: http://user:secret@proxy:1\n',
                      encoding='utf-8')
    with pytest.raises(SystemExit) as stopped:
        main(['--config', str(config), 'doctor'])
    assert '网络代理配置无效' in str(stopped.value)
    assert 'secret' not in str(stopped.value)


def test_doctor_reports_direct_connection_without_any_proxy(config, proxy_environment, capsys):
    doctor(config)
    assert 'Proxy: 直连' in capsys.readouterr().out
