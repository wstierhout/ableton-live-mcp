"""Explicit, recoverable Remote Script setup. Never edits MCP client configuration."""

import argparse
import hashlib
import json
import os
import platform
import shlex
import socket
import subprocess
import tempfile
import time
from importlib import resources
from pathlib import Path

from . import __version__
from .connection import ABLETON_HOST, ABLETON_PORT, UVX_COMMAND

SCRIPT_FOLDER = "AbletonMCP"

# Exact LF-normalized SHA-256 digests of unmodified official Remote Scripts
# shipped by this project. Matching files upgrade in place (with a .bak backup)
# without needing --replace; modified or third-party scripts still require --replace.
_KNOWN_PREVIOUS_SCRIPT_HASHES = {
    "bccd1759a34dec2c7a40cf5d510154709cad1b2b441a74548d1dcac9e3f6b4a7": "2.0.0",
    "43c56bfe6e1be675546a8e2a2afb47bb89f2f890f2e59931c0fc6307ad0a3f56": "1.8.1",
    "093fea4fc3d354239ba8f721ac5e240272e549a708d0026951dd44fac07424cf": "1.8.0",
    "5c69a51ef5916588820275f16d8f8c6f5746ff23b3ae19c7716c85d1e3ae0ffb": "1.7.2/1.7.3",
    "0b7092d3229d776d66bd2148b5ed3505791322ea32a732dd9a18e7fa95e07d9b": "1.7.0/1.7.1",
    "811f83992242730cdd4f56fc5592fd42a8eb59f14204e82174d60645912e24f7": "1.6.0",
    "69cc2bef1a7c746ec240f1f5e629dbea41813686d9c78a2b15994bbb7cd6fc81": "1.5.0",
    "97f97652813b6922e9abc1b251fa76df3a3f7a953eba010b97f966d0927cd7a8": "1.4.0",
    "729ae75b6e214487af370b666f75c9a16d65906e4e3fbd7ed3ca7c86f24c1de3": "1.3.0",
    "163b193c2e69c582a3754a278554b6ec82abdd524a54e746b2f3afd80f1263b8": "1.1.1/1.2.0",
    "92798463bc8666455529921fdd782e35c6a930b8036b403d609048d75032a56d": "1.1.0",
    "90d9a758a06981ad8e27e747102abd004b0b9db71d3a730677b16f67b222df5f": "1.0.x",
}


def _lf(data):
    return data.replace(b"\r\n", b"\n")


def _known_previous_version(data):
    """Return the release label if *data* is an unmodified official prior script."""
    return _KNOWN_PREVIOUS_SCRIPT_HASHES.get(hashlib.sha256(_lf(data)).hexdigest())


def _remote_scripts_dir(user_library=None):
    override = user_library or os.environ.get("ABLETON_USER_LIBRARY")
    if override:
        root = Path(os.path.normpath(os.path.abspath(os.path.expanduser(str(override)))))
        if root.name.casefold() == "remote scripts" or (
            root.name.casefold() == SCRIPT_FOLDER.casefold()
            and root.parent.name.casefold() == "remote scripts"
        ):
            raise ValueError(
                "Pass the User Library directory itself, not its 'Remote Scripts' subfolder."
            )
        return root / "Remote Scripts"
    base = Path.home() / ("Documents" if platform.system() == "Windows" else "Music")
    return base / "Ableton" / "User Library" / "Remote Scripts"


def _remote_script_source():
    return _lf(resources.files(__package__).joinpath("remote_script", "__init__.py").read_bytes())


def _target(user_library=None):
    folder = _remote_scripts_dir(user_library) / SCRIPT_FOLDER
    for candidate in (folder.parent, folder, folder / "__init__.py"):
        if candidate.is_symlink():
            raise ValueError(f"Refusing a symlink at {candidate}; use a real User Library path.")
    return folder / "__init__.py"


def _backup(dest):
    with tempfile.NamedTemporaryFile(
        prefix="__init__.py.", suffix=".bak", dir=dest.parent, delete=False
    ) as backup:
        backup.write(dest.read_bytes())
        return Path(backup.name)


def install(user_library=None, replace=False):
    dest = _target(user_library)
    if not dest.parent.parent.parent.is_dir():
        raise ValueError(
            "User Library not found. Check Live Settings, then use "
            "install --user-library '/path/to/User Library'."
        )
    source = _remote_script_source()
    existing = _lf(dest.read_bytes()) if dest.exists() else None
    if existing == source:
        print(f"Remote Script already matches {__version__}: {dest}")
        return 0
    previous_version = _known_previous_version(existing) if existing is not None else None
    if existing is not None and not replace and previous_version is None:
        raise ValueError(
            f"A different Remote Script exists at {dest}. It may belong to "
            "another Ableton MCP. Review it, then use install --replace to "
            "back up and replace it. Do not enable two bridges on the same port."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    if existing is not None:
        print(f"Recovery copy: {_backup(dest)}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as out:
            temporary = Path(out.name)
            out.write(source)
        temporary.chmod(0o644)
        temporary.replace(dest)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()
    if previous_version is not None:
        print(
            f"Upgraded {previous_version} -> {__version__}: {dest}\n"
            f"Restart Ableton Live to activate {__version__} "
            "(your AbletonMCP Control Surface setting stays intact). Then run doctor."
        )
    else:
        print(
            f"Installed {__version__}: {dest}\nRestart Live. Select AbletonMCP in Settings > "
            "Tempo & MIDI > MIDI > Control Surface, Input/Output None. "
            "Older Live versions: Link, Tempo & MIDI or Link/MIDI > MIDI. Then run doctor."
        )
    return 0


def uninstall(user_library=None):
    dest = _target(user_library)
    if not dest.exists():
        print("Nothing to remove.")
        return 0
    if _lf(dest.read_bytes()) != _remote_script_source():
        raise ValueError(
            "Installed script differs from this package. Refusing to remove it; "
            "review and remove it manually if intended."
        )
    backup = _backup(dest)
    dest.unlink()
    print(f"Removed {dest}. Recovery copy: {backup}. Restart Live to unload it.")
    return 0


def _probe():
    with socket.create_connection((ABLETON_HOST, ABLETON_PORT), timeout=3) as connection:
        connection.settimeout(15)
        deadline = time.monotonic() + 15
        connection.sendall(b'{"type":"get_session_info","params":{}}')
        data = bytearray()
        while len(data) < 1024 * 1024:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Bridge diagnostic deadline exceeded")
            connection.settimeout(remaining)
            chunk = connection.recv(8192)
            if not chunk:
                break
            data.extend(chunk)
            try:
                reply = json.loads(data)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(reply, dict) or reply.get("status") != "success":
                raise ValueError("Remote Script returned an error, not a successful reply.")
            result = reply.get("result")
            if not isinstance(result, dict) or "tempo" not in result:
                raise ValueError("Unexpected service on the configured Ableton port.")
            return result
    raise ValueError("Incomplete or oversized JSON reply from Remote Script.")


def doctor(user_library=None, json_output=False):
    dest = _target(user_library)
    source = _remote_script_source()
    existing = _lf(dest.read_bytes()) if dest.is_file() else None
    script_matches = existing == source
    installed_ver = (
        __version__
        if script_matches
        else (_known_previous_version(existing) if existing is not None else None)
    )
    report = {
        "package_version": __version__,
        "script_path": str(dest),
        "script_installed": existing is not None,
        "script_matches_package": script_matches,
        "expected_sha256": hashlib.sha256(source).hexdigest(),
        "host": ABLETON_HOST,
        "port": ABLETON_PORT,
        "reachable": False,
        "running_script_matches": False,
    }
    if installed_ver is not None:
        report["installed_script_version"] = installed_ver
    try:
        live = _probe()
        raw_proto = live.get("bridge_protocol", 1)
        proto = raw_proto if type(raw_proto) is int else 1
        running_matches = (
            live.get("bridge_version") == __version__
            and proto >= 2
            and live.get("bridge_sha256") == report["expected_sha256"]
        )
        report.update(
            reachable=True,
            live_version=live.get("live_version"),
            running_script_version=live.get("bridge_version"),
            running_script_sha256=live.get("bridge_sha256"),
            running_script_matches=running_matches,
            running_script_origin=(
                "mcp-server-ableton-live"
                if live.get("bridge_version")
                else "unknown_or_other_project"
            ),
            bridge_protocol=proto,
            capabilities=live.get("capabilities", []),
            bridge_update_required=proto < 2,
        )
    except (OSError, ValueError) as exc:
        report["error"] = str(exc)
    report["ok"] = bool(script_matches and report["reachable"] and report["running_script_matches"])
    if not report["ok"]:
        quoted_lib = (
            subprocess.list2cmdline([str(user_library)])
            if platform.system() == "Windows"
            else shlex.quote(str(user_library))
        )
        lib_arg = f" --user-library {quoted_lib}" if user_library else ""
        if existing is not None and not script_matches:
            if installed_ver is not None:
                prefix, flag = f"Installed Remote Script is {installed_ver}. Run", ""
            else:
                prefix, flag = (
                    f"Installed Remote Script does not match {__version__}. Review it, then run",
                    " --replace",
                )
            report["hint"] = (
                f"{prefix} `{UVX_COMMAND} install{flag}{lib_arg}`, restart Live, and rerun doctor."
            )
        elif script_matches and report["reachable"]:
            running_ver = report.get("running_script_version")
            if running_ver:
                report["hint"] = (
                    f"Installed {__version__} on disk, but Live is still running {running_ver}. "
                    f"Restart Ableton Live to load {__version__}, then rerun doctor."
                )
            else:
                report["hint"] = (
                    f"Installed {__version__} on disk, but Live is running an older or other "
                    f"bridge. Restart Ableton Live to load {__version__} and confirm no other "
                    "Control Surface uses this port, then rerun doctor."
                )
        else:
            report["hint"] = (
                f"Run `{UVX_COMMAND} install{lib_arg}` (review --replace if another script "
                "exists), restart Live, select AbletonMCP in Control Surface settings and "
                "dismiss modal dialogs. A script from another project or older release cannot "
                "pass the running-version check."
            )
    if json_output:
        print(json.dumps(report, indent=2))
    else:
        print(f"mcp-server-ableton-live {__version__} setup check\nScript: {dest}")
        for key in (
            "script_installed",
            "script_matches_package",
            "reachable",
            "running_script_matches",
        ):
            print(f"  [{'ok' if report[key] else 'x '}] {key.replace('_', ' ')}")
        if report["reachable"]:
            running_ver = report.get("running_script_version") or "unknown"
            proto = report.get("bridge_protocol", 1)
            live_ver = report.get("live_version")
            live_suffix = f", Live {live_ver}" if live_ver else ""
            print(f"  Running bridge: {running_ver} (protocol {proto}{live_suffix})")
        print("All good." if report["ok"] else report["hint"])
    return 0 if report["ok"] else 1


def run(argv):
    parser = argparse.ArgumentParser(
        prog="mcp-server-ableton-live", description="Run without arguments as an MCP stdio server."
    )
    parser.add_argument("--version", "-V", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "uninstall", "doctor"):
        sub = commands.add_parser(name)
        sub.add_argument("--user-library", help="User Library directory, not Remote Scripts")
        if name == "install":
            sub.add_argument(
                "--replace",
                action="store_true",
                help="Back up and replace a different existing script",
            )
        if name == "doctor":
            sub.add_argument("--json", dest="json_output", action="store_true")
    if argv == ["version"]:
        argv = ["--version"]
    if argv == ["help"]:
        argv = ["--help"]
    try:
        args = vars(parser.parse_args(argv))
        command = args.pop("command")
        return {"install": install, "uninstall": uninstall, "doctor": doctor}[command](**args)
    except (OSError, ValueError) as exc:
        print(f"Setup failed: {exc}")
        return 1
