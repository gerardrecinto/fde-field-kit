import json
import os
import socket
import ssl
import threading
from pathlib import Path

import pytest

from fdekit import preflight, validate, rollout, handoff
from fdekit.cli import main


def test_validate_good():
    assert validate.validate(json.load(open("examples/acme/config-good.json"))) == []


def test_validate_bad_names_each_problem():
    errs = validate.validate(json.load(open("examples/acme/config-bad.json")))
    text = "\n".join(errs)
    assert "region: 'us-west' must be one of" in text
    assert "replicas: expected int, got str" in text
    assert "tls_enabeld: unknown key, did you mean tls_enabled?" in text
    assert "tls_enabled: missing" in text
    assert "admin_email" in text


def test_bool_is_not_an_int():
    cfg = json.load(open("examples/acme/config-good.json"))
    cfg["replicas"] = True
    assert any("replicas: expected int" in e for e in validate.validate(cfg))


def test_invalid_json_points_at_the_spot(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"site": ')
    assert "line 1" in validate.load_and_validate(p)[0]


def test_tcp_open_and_closed():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    assert preflight.check_tcp("127.0.0.1", port).ok
    s.close()
    r = preflight.check_tcp("127.0.0.1", port, timeout=1)
    assert not r.ok and r.fix


def test_disk_and_tool():
    assert preflight.check_disk("/", 0.001).ok
    assert not preflight.check_disk("/", 10**9).ok
    assert not preflight.check_tool("definitely-not-installed", "1.0").ok
    assert preflight.check_tool("python3", "3.0").ok


def test_missing_mount_is_a_result_and_the_other_checks_still_run(tmp_path, capsys):
    spec = tmp_path / "env.toml"
    spec.write_text(f"""[[disk]]
path = '{tmp_path / "data"}'
min_gb = 1
[[tools]]
name = "python3"
min_version = "3.0"
""")
    assert main(["preflight", str(spec)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  disk" in out and "mount" in out
    assert "PASS  tool python3" in out


@pytest.mark.parametrize("code, fix", [
    (10, "renew"),          # expired
    (9, "clock"),           # not valid yet
    (62, "hostname"),       # wrong name
    (18, "CA bundle"),      # self-signed
    (19, "CA bundle"),      # private root
    (20, "CA bundle"),      # issuer not known
])
def test_tls_next_step_fits_the_certificate_problem(monkeypatch, code, fix):
    err = ssl.SSLCertVerificationError(1, "certificate verify failed")
    err.verify_code = code

    class Context:
        def wrap_socket(self, *a, **k):
            raise err

    monkeypatch.setattr(ssl, "create_default_context", Context)
    with socket.create_server(("127.0.0.1", 0)) as s:
        r = preflight.check_tls("127.0.0.1", s.getsockname()[1])
    assert not r.ok and fix in r.fix


def test_tls_next_step_when_there_is_no_tls():
    # The port is closed.
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert "firewall" in preflight.check_tls("127.0.0.1", port, timeout=1).fix

    # The name does not resolve.
    assert "resolver" in preflight.check_tls("no-such-host.invalid").fix

    # The port is open and speaks something else.
    with socket.create_server(("127.0.0.1", 0)) as s:
        def answer():
            c, _ = s.accept()
            with c:
                c.recv(1024)
                c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        th = threading.Thread(target=answer)
        th.start()
        r = preflight.check_tls("127.0.0.1", s.getsockname()[1])
        th.join()
    assert "TLS 1.2" in r.fix


def test_preflight_cli_exit_codes():
    assert main(["preflight", "examples/acme/env.toml"]) == 0
    assert main(["preflight", "examples/acme/env-broken.toml"]) == 1


def _site(root: Path, name, v2_ok=True):
    for v, ok in (("v1", True), ("v2", v2_ok)):
        d = root / name / "releases" / v
        d.mkdir(parents=True)
        (d / "health.sh").write_text("exit 0\n" if ok else "exit 1\n")
    (root / name / "current").symlink_to("releases/v1")
    return root / name


def test_rollout_rolls_back_and_stops(tmp_path):
    a, b, c = _site(tmp_path, "a"), _site(tmp_path, "b", v2_ok=False), _site(tmp_path, "c")
    rec = rollout.rollout([a, b, c], "v2", ["sh", "health.sh"], record_path=tmp_path / "r.json")
    assert rec["status"] == "failed"
    assert [s["result"] for s in rec["sites"]] == ["upgraded", "rolled_back", "not_started"]
    assert rollout.current(a) == "v2"
    assert rollout.current(b) == "v1"
    assert rollout.current(c) == "v1"  # later wave never started


def test_rollout_all_ok(tmp_path):
    sites = [_site(tmp_path, n) for n in "ab"]
    rec = rollout.rollout(sites, "v2", ["sh", "health.sh"], wave_size=2)
    assert rec["status"] == "ok" and all(rollout.current(s) == "v2" for s in sites)


def test_rollout_missing_release_is_skipped(tmp_path):
    a = _site(tmp_path, "a")
    rec = rollout.rollout([a], "v9", ["sh", "health.sh"])
    assert rec["sites"][0]["result"] == "skipped" and rollout.current(a) == "v1"


def test_handoff_mentions_failure(tmp_path):
    a, b = _site(tmp_path, "a"), _site(tmp_path, "b", v2_ok=False)
    rollout.rollout([a, b], "v2", ["sh", "health.sh"], record_path=tmp_path / "r.json")
    note = handoff.render(tmp_path / "r.json")
    assert "rolled_back" in note and "Not finished" in note and "back on v1" in note
