from contextlib import closing
from pathlib import Path
import socket
import subprocess
import time
from urllib.request import urlopen

REPO = Path(__file__).resolve().parents[2]


def loopback_ports():
    with closing(socket.socket()) as gateway, closing(socket.socket()) as upstream:
        gateway.bind(("127.0.0.1", 0))
        upstream.bind(("127.0.0.1", 0))
        return gateway.getsockname()[1], upstream.getsockname()[1]


def wait_for(check):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError("condition timed out")


def health(url, *, context=None):
    with urlopen(url + "/health", timeout=0.3, context=context) as reply:
        return reply.status == 200


def start_process(stack, command, env, log):
    with log.open("ab") as stream:
        process = subprocess.Popen(command, env=env, stdout=stream, stderr=stream)
    stack.callback(stop_process, process)
    return process


def start_server(stack, command, env, log, url, *, context=None):
    process = start_process(stack, command, env, log)
    wait_for(lambda: health(url, context=context))
    return process


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
