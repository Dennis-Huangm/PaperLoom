"""Keep the launcher alive while a requested restart loads a fresh interpreter."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import threading


RESTART = 75


def supervise(config, port, *, managed_nonce=None, open_browser=False):
    command = [sys.executable, '-m', 'paperloom.runtime.gui_process', str(config), str(port)]
    if managed_nonce:
        command.extend(["--managed-nonce", managed_nonce])
    flags = subprocess.CREATE_NO_WINDOW if managed_nonce and os.name == 'nt' else 0
    while True:
        arguments = command + (['--open-browser'] if open_browser else [])
        open_browser = False
        with subprocess.Popen(arguments, creationflags=flags) as child:
            try:
                result = child.wait()
            except KeyboardInterrupt:
                # Both console processes receive Ctrl+C. Let Uvicorn drain its workers.
                child.wait()
                return 0
        if result != RESTART:
            return result


def restartable_server(app, port, *, open_browser=False):
    import uvicorn
    class GuiServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if open_browser and self.started:
                import webbrowser
                threading.Thread(target=webbrowser.open, args=(f'http://127.0.0.1:{port}',), daemon=True).start()

    server = GuiServer(uvicorn.Config(app, host='127.0.0.1', port=port,
                                           log_level='info', timeout_graceful_shutdown=30))
    restart = threading.Event()
    app.state.shutdown_requested = threading.Event()

    def request_restart():
        restart.set()
        app.state.shutdown_requested.set()
        server.should_exit = True

    app.state.request_restart = request_restart
    return server, restart


def run(config, port, managed_nonce=None, open_browser=False):
    if managed_nonce:
        from ..desktop_gui import serve
        directory = config.parent / 'run' / '.desktop-gui'
        if (directory / f'{managed_nonce}.stop').exists():
            return 0
        return serve(config, port, directory, directory / f'gui-{port}.json', managed_nonce)

    from ..cli import _load_dotenv
    from ..web import create_app
    _load_dotenv(config.parent / '.env')
    app = create_app(config)
    server, restart = restartable_server(app, port, open_browser=open_browser)
    server.run()
    if restart.is_set():
        # Lifespan shutdown requested cancellation. Finish before reopening the same job store.
        app.state.jobs.executor.shutdown(wait=True)
        return RESTART
    return 0 if server.started else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('config', type=Path)
    parser.add_argument('port', type=int)
    parser.add_argument('--managed-nonce')
    parser.add_argument('--open-browser', action='store_true')
    raise SystemExit(run(**vars(parser.parse_args())))
