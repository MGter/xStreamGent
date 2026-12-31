#!/usr/bin/env python3
"""Exercise the real installed Web evaluation with a synthetic loopback provider.

No paid models, user data, or checkout is used by the installed service.
Run after scripts/package.sh: uv run python scripts/evaluation_managed_smoke.py dist/xsgent-*.tar.gz
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "installed-eval-smoke"
TOKEN = "synthetic-managed-evaluation-smoke-token"
PRICE = {
    "model": MODEL, "input_per_million": 0.15, "output_per_million": 0.6,
    "cached_input_per_million": 0.003, "cache_write_per_million": None,
    "cache_write_5m_per_million": None, "cache_write_1h_per_million": None,
    "currency": "USD",
}


class MockProvider(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *_args):
        pass

    def _write(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._write(json.dumps({
            "object": "list", "data": [{"id": MODEL, "object": "model"}],
        }).encode(), "application/json")

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        assert payload.get("model") == MODEL
        assert self.path.endswith("/chat/completions"), self.path
        MockProvider.calls += 1
        common = {"id": f"synthetic-{MockProvider.calls}", "object": "chat.completion.chunk",
                  "created": 1, "model": MODEL}
        chunks = [
            {**common, "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "content": "Synthetic smoke response; task intentionally unsolved.",
            }, "finish_reason": None}]},
            {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {**common, "choices": [], "usage": {
                "prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010,
                "prompt_tokens_details": {"cached_tokens": 0},
            }},
        ]
        if payload.get("stream"):
            content = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
            self._write((content + "data: [DONE]\n\n").encode(), "text/event-stream")
        else:
            self._write(json.dumps({
                **common, "object": "chat.completion",
                "choices": [{"index": 0, "message": {
                    "role": "assistant", "content": "Synthetic smoke response.",
                }, "finish_reason": "stop"}],
                "usage": chunks[-1]["usage"],
            }).encode(), "application/json")


def wait_for(fn, *, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(0.2)
    raise AssertionError("timed out awaiting installed evaluation")


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port, path, payload=None):
    origin = f"http://127.0.0.1:{port}"
    cookie = hashlib.sha256(b"xsgent-web:" + TOKEN.encode()).hexdigest()
    request = urllib.request.Request(
        origin + path,
        headers={
            "Cookie": f"xsgent_web_{port}={cookie}",
            "Origin": origin, "Content-Type": "application/json",
        },
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=15) as r:
        return json.load(r)


def _isolated_env(root: Path):
    home = root / "home"
    data = home / ("eval-smoke-" + uuid.uuid4().hex)
    data.mkdir(parents=True, exist_ok=False)
    # Explicit control-plane variables only; no configured model/API credentials inherited.
    keep = {
        "PATH", "LANG", "LC_ALL", "UV_CACHE_DIR", "UV_OFFLINE", "UV_PYTHON",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    }
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(
        HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"), XSGENT_HOME=str(data),
        XSGENT_MANAGED_ROOT=str(root / "managed"), XSGENT_BIN_DIR=str(root / "bin"),
        NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
        PYTHONUTF8="1",
    )
    return env


def smoke(root: Path, bundle: Path | None, *, live_suite: str = "e1"):
    env = _isolated_env(root)
    home = Path(env["HOME"])
    data = Path(env["XSGENT_HOME"])
    if bundle is not None:
        # Trusted local build artifact supplied by the current smoke command.
        extract = root / "extract"
        extract.mkdir()
        shutil.unpack_archive(bundle, extract, filter="data")
        installer = next(extract.glob("xsgent-*/install.sh"))
        subprocess.run(
            ["bash", str(installer), "--managed"], env=env, cwd=extract, check=True, timeout=240
        )
    # The test provider is local; do not inherit an unrelated host proxy.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(name, None)
    launcher = root / "bin/xsgent"
    python = root / "managed/current/.venv/bin/python"
    assert launcher.is_file() and python.is_file(), "managed installation is missing"
    (data / "web-token").write_text(TOKEN, encoding="utf-8")
    os.chmod(data / "web-token", 0o600)
    provider = ThreadingHTTPServer(("127.0.0.1", 0), MockProvider)
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    MockProvider.calls = 0
    (data / "config.toml").write_text(
        f'api_key = "synthetic-only"\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\n'
        f'model = "{MODEL}"\napi_format = "openai-chat"\nsuggest_next = false\n'
        'checkpoints = false\n',
        encoding="utf-8",
    )
    # 真 Web 通过本机 Magpie 费率快照准入，评测子进程必须持有冻结定价。
    magpie = home / ".cache/xsgent/magpie-prices.json"
    magpie.parent.mkdir(parents=True, exist_ok=True)
    magpie.write_text(json.dumps([PRICE]), encoding="utf-8")
    port = _port()
    with (root / "web-smoke.log").open("wb") as log:
        proc = subprocess.Popen(
            [str(launcher), "web", "--host", "127.0.0.1", "--port", str(port),
             "--no-open", "--cwd", str(home)],
            cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        )
        try:
            def ready():
                try:
                    return _request(port, "/api/evaluation")
                except (OSError, ValueError, urllib.error.URLError):
                    return None

            snapshot = wait_for(ready, timeout=45)
            assert snapshot["available"] and snapshot["install_kind"] == "wheel", snapshot
            assert PRICE in snapshot["prices"], snapshot

            def start(mode, **options):
                job = _request(port, "/api/evaluation/start", {
                    "id": uuid.uuid4().hex, "mode": mode, **options,
                })
                assert job["artifact_sha256"] and job["sha"] is None, job
                return job["id"]

            def state(job_id):
                jobs = _request(port, "/api/evaluation")["jobs"]
                return next(j for j in jobs if j["id"] == job_id)

            def finished(job_id):
                row = state(job_id)
                return row if row["status"] not in ("queued", "running", "pausing") else None

            preflight = start("preflight")
            check = wait_for(lambda: finished(preflight))
            source_tasks = Path(__file__).resolve().parents[1] / "evals" / "tasks"
            expected_tasks = {p.parent.name for p in source_tasks.glob("*/task.toml")}
            assert (
                check["status"] == "complete" and check["completed"] == len(expected_tasks)
            ), check
            assert {row["task"] for row in check["checks"]} == expected_tasks, check
            assert check["suite"] == "all"
            assert MockProvider.calls == 0
            print(
                f"installed strict preflight: {len(expected_tasks)}/{len(expected_tasks)}, "
                "zero provider calls", flush=True,
            )
            fake = start("fake")
            simulated = wait_for(lambda: finished(fake))
            assert simulated["status"] == "complete" and simulated["completed"] == 60, simulated
            assert MockProvider.calls == 0
            report = _request(port, f"/api/evaluation/{fake}/export")
            assert report["job"]["completed"] == 60 and report["job"]["known_cost_usd"] is None
            assert "provider_snapshot" not in report
            assert _request(port, "/api/evaluation/delete", {
                "id": fake, "acknowledge_delete": True,
            })["deleted"] == fake
            print("installed fake paired run: 60/60, export/delete, zero calls", flush=True)
            cpp_fake = start("fake", suite="cpp")
            cpp = wait_for(lambda: finished(cpp_fake))
            assert cpp["status"] == "complete" and cpp["completed"] == 60, cpp
            assert cpp["suite"] == "cpp" and MockProvider.calls == 0
            cpp_report = _request(port, f"/api/evaluation/{cpp_fake}/export")
            assert cpp_report["job"]["suite"] == "cpp"
            cpp_ids = {
                p.parent.name for p in source_tasks.glob("cpp-*/task.toml")
                if "cpp-engineering" in p.read_text(encoding="utf-8")
            }
            assert len(cpp_ids) == 10
            assert {row["task"] for row in cpp["attempts"]} == cpp_ids
            assert {row["task_id"] for row in cpp_report["evidence"]["attempts"]} == cpp_ids
            print("installed C++ fake paired run: 60/60, zero calls", flush=True)
            triage_fake = start("fake", suite="triage")
            triage = wait_for(lambda: finished(triage_fake))
            assert triage["status"] == "complete" and triage["completed"] == 60, triage
            assert triage["suite"] == "triage" and MockProvider.calls == 0
            triage_report = _request(port, f"/api/evaluation/{triage_fake}/export")
            triage_ids = {
                p.parent.name for p in source_tasks.glob("triage-*/task.toml")
            }
            assert len(triage_ids) == 10
            assert {row["task"] for row in triage["attempts"]} == triage_ids
            assert {row["strategy"] for row in triage["attempts"]} == {
                "single", "subagent_readonly",
            }
            assert {row["task_id"] for row in triage_report["evidence"]["attempts"]} == triage_ids
            print("installed system-triage fake paired run: 60/60, zero calls", flush=True)
            live = start(
                "live", suite=live_suite, model=MODEL, price=PRICE, effort="medium",
                acknowledge_cost=True,
                attempt_usd=.5, pilot_usd=6, total_usd=30,
                pilot_tokens=12000000, total_tokens=60000000,
            )
            completed = wait_for(lambda: (
                row if (row := state(live))["completed"] >= 1 or finished(live) else None
            ), timeout=180)
            if completed["status"] in ("queued", "running", "pausing"):
                _request(port, "/api/evaluation/pause", {"id": live})
            paused = wait_for(lambda: finished(live))
            assert paused["status"] == "paused" and paused["current"] is None, paused
            if paused["completed"] < 12:
                assert paused["reason"] == "operator_paused" and paused["resumable"], paused
                _request(port, "/api/evaluation/resume", {
                    "id": live, "acknowledge_cost": True, "continue_full": False,
                })
            final = wait_for(lambda: finished(live))
            assert final["completed"] == 12 and final["suite"] == live_suite, final
            ledger = json.loads((data / "evaluations" / live / "ledger.json").read_text())
            assert ledger["price_snapshot"]["source"] == "magpie", ledger["price_snapshot"]
            assert MockProvider.calls > 0 and final["completed"] >= 1, final
            assert final["reason"] == "stop_after_settled_reached", final
            assert final["status"] == "paused" and final["current"] is None, final
            records = [
                row for rows in ledger["results_by_strategy"].values() for row in rows
            ]
            assert len(records) == 12 and all(
                row.get("observed_harness_artifact_sha256") == final["artifact_sha256"]
                and row.get("observed_harness_sha") is None and not row.get("fake")
                and row.get("observed_main_models") == [MODEL]
                and row.get("cost_complete") is True and row.get("usage_verified") is True
                for row in records
            ), records
            assert all(
                {span["kind"] for span in row.get("execution_spans", ())}
                >= {"budget_wait", "logical_stream"} for row in records
            ), "installed runtime admission telemetry is missing"
            evidence = _request(port, f"/api/evaluation/{live}/export")["evidence"]
            assert len(evidence["attempts"]) == 12
            if live_suite == "cpp":
                assert {row["task_id"] for row in evidence["attempts"]} == {
                    "cpp-config-crlf", "cpp-multifile-log-aggregate",
                }
            assert all(a["event_topology"] for a in evidence["attempts"])
            assert "provider_snapshot" not in evidence
            print(
                f"installed real-mode synthetic provider: {len(records)} settled attempts; "
                "exact installed artifact observed, cost/usage verified, pause/resume, no paid API",
                flush=True,
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            provider.shutdown()
            provider.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path, nargs="?")
    parser.add_argument("--installed-dir", type=Path)
    parser.add_argument("--live-suite", choices=("e1", "cpp"), default="e1")
    args = parser.parse_args()
    if bool(args.bundle) == bool(args.installed_dir):
        parser.error("provide exactly one built bundle or --installed-dir")
    if args.installed_dir:
        smoke(args.installed_dir.resolve(), None, live_suite=args.live_suite)
    else:
        with tempfile.TemporaryDirectory(prefix="xsgent-managed-eval-smoke-") as tmp:
            smoke(Path(tmp), args.bundle.resolve(), live_suite=args.live_suite)


if __name__ == "__main__":
    main()
