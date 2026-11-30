import json

import pytest

from ableton_live_mcp import __version__, cli


def test_install_creates_missing_remote_scripts_and_is_idempotent(tmp_path):
    assert cli.install(tmp_path) == 0
    dest = tmp_path / "Remote Scripts" / "AbletonMCP" / "__init__.py"
    assert dest.read_bytes() == cli._remote_script_source()
    assert cli.install(tmp_path) == 0
    assert not list(dest.parent.glob("*.bak"))


def test_replace_requires_opt_in_and_preserves_every_backup(tmp_path):
    cli.install(tmp_path)
    dest = cli._target(tmp_path)
    for old in (b"other bridge", b"older version"):
        dest.write_bytes(old)
        with pytest.raises(ValueError, match="different"):
            cli.install(tmp_path)
        assert dest.read_bytes() == old
        cli.install(tmp_path, replace=True)
    backups = {p.read_bytes() for p in dest.parent.glob("*.bak")}
    assert backups == {b"other bridge", b"older version"}


def test_upgrade_from_known_official_1x_release_is_seamless_and_backs_up(
    tmp_path, monkeypatch, capsys
):
    cli.install(tmp_path)
    capsys.readouterr()
    dest = cli._target(tmp_path)

    # Simulate an unmodified official 1.8.1 script (including Windows CRLF line endings).
    old_lf = b"# official 1.8.1 remote script bytes\n"
    old_digest = cli.hashlib.sha256(old_lf).hexdigest()
    monkeypatch.setitem(cli._KNOWN_PREVIOUS_SCRIPT_HASHES, old_digest, "1.8.1")
    old_crlf = old_lf.replace(b"\n", b"\r\n")
    dest.write_bytes(old_crlf)

    assert cli.install(tmp_path) == 0
    out = capsys.readouterr().out
    assert f"Upgraded 1.8.1 -> {__version__}" in out
    assert dest.read_bytes() == cli._remote_script_source()
    assert {p.read_bytes() for p in dest.parent.glob("*.bak")} == {old_crlf}

    # Modified or foreign scripts still require explicit --replace.
    dest.write_bytes(old_lf + b"# user customization\n")
    with pytest.raises(ValueError, match="another Ableton MCP"):
        cli.install(tmp_path)


def test_doctor_plain_text_guides_upgrade_and_restart(tmp_path, monkeypatch, capsys):
    cli.install(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr(
        cli,
        "_probe",
        lambda: {"tempo": 120, "bridge_version": "1.8.1", "live_version": "12.4.16"},
    )
    assert cli.doctor(tmp_path) == 1
    out = capsys.readouterr().out
    assert "Running bridge: 1.8.1 (protocol 1, Live 12.4.16)" in out
    assert "Restart Ableton Live" in out

    # Older <1.8.0 or third-party bridge (no bridge_version) while 2.0.0 is already on disk.
    monkeypatch.setattr(cli, "_probe", lambda: {"tempo": 120})
    assert cli.doctor(tmp_path) == 1
    out = capsys.readouterr().out
    assert f"Installed {__version__} on disk" in out
    assert "Restart Ableton Live" in out

    # Known official 1.x script on disk -> plain `install` (no --replace needed).
    old_official = b"# official 1.8.1\n"
    monkeypatch.setitem(
        cli._KNOWN_PREVIOUS_SCRIPT_HASHES,
        cli.hashlib.sha256(old_official).hexdigest(),
        "1.8.1",
    )
    cli._target(tmp_path).write_bytes(old_official)
    assert cli.doctor(tmp_path) == 1
    out = capsys.readouterr().out
    assert "Installed Remote Script is 1.8.1." in out
    assert "--replace" not in out

    # Unknown/foreign script on disk -> still advises review + --replace.
    cli._target(tmp_path).write_bytes(b"foreign script on disk")
    assert cli.doctor(tmp_path) == 1
    out = capsys.readouterr().out
    assert "install --replace" in out


def test_missing_library_and_symlink_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="not found"):
        cli.install(tmp_path / "missing")
    (tmp_path / "Remote Scripts").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        cli.install(tmp_path)


def test_uninstall_preserves_recovery_and_refuses_foreign_script(tmp_path):
    cli.install(tmp_path)
    dest = cli._target(tmp_path)
    assert cli.uninstall(tmp_path) == 0
    assert not dest.exists()
    assert next(dest.parent.glob("*.bak")).read_bytes() == cli._remote_script_source()
    dest.write_bytes(b"foreign")
    with pytest.raises(ValueError):
        cli.uninstall(tmp_path)


def test_doctor_requires_running_and_installed_version_match(tmp_path, monkeypatch, capsys):
    cli.install(tmp_path)
    capsys.readouterr()
    monkeypatch.setattr(cli, "_probe", lambda: {"tempo": 120})
    assert cli.doctor(tmp_path, json_output=True) == 1
    origin = json.loads(capsys.readouterr().out)["running_script_origin"]
    assert origin == "unknown_or_other_project"
    monkeypatch.setattr(cli, "_probe", lambda: {"tempo": 120, "bridge_version": "old"})
    assert cli.doctor(tmp_path, json_output=True) == 1
    assert json.loads(capsys.readouterr().out)["running_script_origin"] == "mcp-server-ableton-live"
    monkeypatch.setattr(cli, "_probe", lambda: {"tempo": 120, "bridge_version": __version__})
    assert cli.doctor(tmp_path, json_output=True) == 1
    capsys.readouterr()
    monkeypatch.setattr(
        cli, "_probe", lambda: {"tempo": 120, "bridge_version": __version__, "bridge_protocol": 2}
    )
    assert cli.doctor(tmp_path, json_output=True) == 1
    capsys.readouterr()
    monkeypatch.setattr(
        cli,
        "_probe",
        lambda: {
            "tempo": 120,
            "bridge_version": __version__,
            "bridge_protocol": 2,
            "bridge_sha256": cli.hashlib.sha256(cli._remote_script_source()).hexdigest(),
        },
    )
    assert cli.doctor(tmp_path, json_output=True) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    cli._target(tmp_path).write_bytes(b"old script on disk")
    assert cli.doctor(tmp_path) == 1


@pytest.mark.parametrize("reply", [b'{"status":"error"}', b'{"status":"success","result":{}}'])
def test_probe_rejects_errors_and_wrong_service(reply, monkeypatch):
    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, _):
            pass

        def sendall(self, _):
            pass

        def recv(self, _):
            return reply

    monkeypatch.setattr(cli.socket, "create_connection", lambda *a, **kw: Socket())
    with pytest.raises(ValueError):
        cli._probe()


def test_user_library_override(tmp_path, monkeypatch):
    monkeypatch.setenv("ABLETON_USER_LIBRARY", str(tmp_path))
    assert cli._remote_scripts_dir() == tmp_path / "Remote Scripts"
    assert cli._remote_scripts_dir(tmp_path / "explicit") == tmp_path / "explicit/Remote Scripts"
    with pytest.raises(ValueError, match="Remote Scripts"):
        cli._remote_scripts_dir(tmp_path / "Remote Scripts")
    with pytest.raises(ValueError, match="Remote Scripts"):
        cli._remote_scripts_dir(tmp_path / "Remote Scripts" / "AbletonMCP")


def test_patch_201_crlf_parity_json_hints_and_non_int_protocol(tmp_path, monkeypatch, capsys):
    cli.install(tmp_path)
    dest = cli._target(tmp_path)
    # Windows CRLF copy of the same script still matches install, doctor, and uninstall.
    crlf_copy = cli._remote_script_source().replace(b"\n", b"\r\n")
    dest.write_bytes(crlf_copy)
    assert cli.install(tmp_path) == 0
    capsys.readouterr()

    # Non-integer bridge_protocol never crashes doctor with TypeError, and JSON carries hint.
    monkeypatch.setattr(
        cli,
        "_probe",
        lambda: {"tempo": 120, "bridge_version": "1.8.1", "bridge_protocol": "2"},
    )
    assert cli.doctor(tmp_path, json_output=True) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["bridge_protocol"] == 1
    assert payload["installed_script_version"] == __version__
    assert "Restart Ableton Live" in payload["hint"]

    # Uninstall also accepts a CRLF copy of the matching package script.
    assert cli.uninstall(tmp_path) == 0
    capsys.readouterr()

    # Doctor preserves --user-library in its JSON hint when an older official script is on disk.
    old_200 = b"# old 2.0.0 placeholder\n"
    monkeypatch.setitem(
        cli._KNOWN_PREVIOUS_SCRIPT_HASHES,
        cli.hashlib.sha256(old_200).hexdigest(),
        "2.0.0",
    )
    dest.write_bytes(old_200)
    assert cli.doctor(tmp_path, json_output=True) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["installed_script_version"] == "2.0.0"
    assert "--user-library" in payload["hint"] and "--replace" not in payload["hint"]
    assert cli.install(tmp_path) == 0
