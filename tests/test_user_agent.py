"""The HTTP User-Agent comes from USER_AGENT_EMAIL; without it no entry point makes a request."""
import json
import os
import subprocess
import sys
import urllib.request

import pytest

import coleta
import painel
import round_runner
import serve
from conftest import ROOT, FakeTransport, ok

VAR = "USER_AGENT_EMAIL"
PANEL = {
    "camara": {"items": [{"id": 1000, "siglaTipo": "PL"}]},
    "senado": {"items": [{"codigoMateria": 1, "processo_id": 10, "identificacao": "PLP 1/2026"}]},
}


# ------------------------------------------------------------------ header built from the variable
def test_user_agent_is_built_from_the_variable():
    assert coleta.user_agent({VAR: "me@example.com"}) == "CPDD (me@example.com)"
    assert coleta.user_agent({VAR: "  me@example.com \n"}) == "CPDD (me@example.com)"


def test_user_agent_reads_the_process_environment_by_default(monkeypatch):
    monkeypatch.setenv(VAR, "proc@example.com")
    assert coleta.user_agent() == "CPDD (proc@example.com)"


def test_coleta_main_sends_the_header_built_from_the_variable(tmp_path):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    headers = []

    def spy(url, hdrs, timeout):
        headers.append(dict(hdrs))
        return ok({"dados": []})

    rc = coleta.main(["--slot", "2026-11-19T08:00", "--dry-run", "--painel", str(tmp_path / "painel.json")],
                     transport=spy, sleep=lambda s: None, env={VAR: "me@example.com"})
    assert rc == 0 and headers
    assert {h["User-Agent"] for h in headers} == {"CPDD (me@example.com)"}


# ------------------------------------------------------------------ missing / blank: refused before any request
BAD_ENVS = [pytest.param({}, id="missing"), pytest.param({VAR: ""}, id="empty"),
            pytest.param({VAR: "  \t"}, id="blank")]


def _assert_refused(rc, transport, capsys):
    cap = capsys.readouterr()
    assert rc == 2
    assert transport.calls == []
    lines = (cap.err + cap.out).strip().splitlines()
    assert len(lines) == 1 and VAR in lines[0] and ".env.example" in lines[0]


@pytest.mark.parametrize("env", BAD_ENVS)
def test_coleta_refuses_without_user_agent_email(env, tmp_path, capsys):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    t = FakeTransport()
    rc = coleta.main(["--slot", "2026-11-19T08:00", "--dry-run", "--painel", str(tmp_path / "painel.json")],
                     transport=t, env=env)
    _assert_refused(rc, t, capsys)


@pytest.mark.parametrize("env", BAD_ENVS)
def test_painel_refuses_without_user_agent_email(env, tmp_path, capsys):
    t = FakeTransport()
    out = tmp_path / "painel.json"
    rc = painel.main(["--out", str(out)], transport=t, env=env)
    _assert_refused(rc, t, capsys)
    assert not out.exists()


@pytest.mark.parametrize("env", BAD_ENVS)
@pytest.mark.parametrize("extra", [[], ["--test"]])
def test_round_runner_refuses_without_user_agent_email(env, extra, tmp_path, capsys):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    t = FakeTransport()
    rc = round_runner.main(extra + ["--slot", "2026-12-02T08:00"], env=env, transport=t, root=tmp_path)
    cap = capsys.readouterr()
    assert rc == 2 and t.calls == []
    assert VAR in cap.err and ".env.example" in cap.err
    assert not (tmp_path / "data").exists() and not (tmp_path / "data_test").exists()


@pytest.mark.parametrize("env", BAD_ENVS)
def test_serve_logs_the_message_and_exits_nonzero(env, capsys):
    rc = serve.main(env=env)
    cap = capsys.readouterr()
    assert rc == 2
    assert VAR in cap.err and ".env.example" in cap.err


@pytest.mark.parametrize("script,args", [
    ("coleta.py", ["--dry-run"]),
    ("painel.py", ["--out", "ignored.json"]),
    ("round_runner.py", []),
    ("serve.py", []),
])
def test_scripts_exit_2_with_a_one_line_message_when_variable_is_unset(script, args, tmp_path):
    env = {k: v for k, v in os.environ.items() if k != VAR}
    r = subprocess.run([sys.executable, str(ROOT / script), *args], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 2, r.stderr
    assert len((r.stdout + r.stderr).strip().splitlines()) == 1
    assert ".env.example" in r.stderr
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------ the suite never reaches the network
def test_real_network_is_blocked_in_tests():
    with pytest.raises(AssertionError, match="real network"):
        urllib.request.urlopen("http://127.0.0.1:9/")


# ------------------------------------------------------------------ empty window variables fall back to the defaults
def test_round_runner_empty_window_variables_use_the_defaults(tmp_path, capsys):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    env = {VAR: "me@example.com", "FIRST_SLOT": "", "LAST_SLOT": ""}
    t = FakeTransport()
    round_runner.main(["--now", "2030-01-02T09:00"], env=env, transport=t, root=tmp_path)
    out = capsys.readouterr().out
    assert f"window={round_runner.FIRST_SLOT}..{round_runner.LAST_SLOT}" in out
    assert t.calls == []   # 2030 is outside the default window: nothing collected


def test_serve_empty_window_variables_use_the_defaults(tmp_path):
    srv = serve.Server(root=tmp_path, env={"FIRST_SLOT": "", "LAST_SLOT": ""})
    assert (srv.first, srv.last) == (round_runner.FIRST_SLOT, round_runner.LAST_SLOT)
