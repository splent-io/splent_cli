"""`docker stop` reaches gunicorn, so what it is answering gets finished.

Docker signals the container's main process, the entrypoint. It used to stay
as a shell with the server under it, and the shell kept the signal: Docker
waited ten seconds and killed everything, requests half answered included.
"""

import os
import signal
import subprocess
import time

import pytest

from splent_cli.utils.template_drift import product_ctx, render_template

SERVER = """#!/bin/bash
exec python3 -c '
import signal, sys
def stop(*_):
    print("server finished its requests", flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
print("server ready", flush=True)
signal.pause()
'
"""


@pytest.fixture
def entrypoint(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in (
        "02_0_db_wait_connection",
        "02_2_db_create_splent_migrations",
        "03_initialize_migrations",
        "04_handle_migrations",
    ):
        (scripts / f"{name}.sh").write_text(f"echo ran {name}\n")
    (scripts / "05_1_start_app_prod.sh").write_text(SERVER)
    text = render_template(
        "product/product_entrypoint.prod.sh.j2", product_ctx("probe_app")
    )
    text = text.replace("/workspace/probe_app/scripts", str(scripts))
    text = text.replace('LOG_DIR="/var/log/splent"', f'LOG_DIR="{tmp_path}/log"')
    text = text.replace('APP_USER="splent"', 'APP_USER="nobody_made_this_user"')
    script = tmp_path / "entrypoint.sh"
    script.write_text(text)
    return script


def _wait_for(text, log, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if log.exists() and text in log.read_text():
            return True
        time.sleep(0.05)
    return False


def test_the_server_hears_the_stop(entrypoint, tmp_path):
    log = tmp_path / "log" / "entrypoint.log"
    process = subprocess.Popen(
        ["bash", str(entrypoint)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        assert _wait_for("server ready", log)
        assert "ran 04_handle_migrations" in log.read_text()
        process.send_signal(signal.SIGTERM)
        assert process.wait(5) == 0
        assert _wait_for("server finished its requests", log)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
