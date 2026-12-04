"""PowerShell is run one way (wick/powershell.py): plain text for ordinary scripts, and for administrator work a
fixed script on the command line with what varies in a data file it checks."""

import base64
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from wick import powershell


@contextmanager
def elevated_calls():
    """Capture what run_elevated would run as administrator: [(script, data)], decoded from the command the
    (not elevated) PowerShell gets. The data file is read while it still exists."""
    calls = []

    def fake_run(command, **_kwargs):
        encoded = re.search(r"'-EncodedCommand', '([A-Za-z0-9+/=]+)'", command).group(1)
        script = base64.b64decode(encoded).decode("utf-16-le")
        match = re.search(r"-LiteralPath '((?:[^']|'')+)' \| ConvertFrom-Json", script)
        data = json.loads(Path(match.group(1).replace("''", "'")).read_text(encoding="utf-8")) if match else None
        calls.append((script, data))
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch.object(powershell, "run", side_effect=fake_run):
        yield calls


def test_quote_keeps_everything_literal():
    assert powershell.quote("it's $(rm -r /)") == "'it''s $(rm -r /)'"


def test_encoded_commands_round_trip():
    script = "Write-Output 'å ä ö'\nexit 3"
    assert base64.b64decode(powershell.encode(script)).decode("utf-16-le") == script


def test_elevated_command_carries_the_script_and_reads_data_from_its_file(tmp_path):
    data = tmp_path / "x's data.json"
    command = powershell.elevated_command("Do-Thing $data.items", data)
    assert "-Verb RunAs" in command and "-WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode" in command
    assert "ExecutionPolicy" not in command and "Do-Thing" not in command        # (only inside the encoding)
    script = base64.b64decode(re.search(r"'-EncodedCommand', '([^']+)'", command).group(1)).decode("utf-16-le")
    assert script.endswith("Do-Thing $data.items")
    assert f"-LiteralPath {powershell.quote(data)} | ConvertFrom-Json" in script


def test_run_elevated_writes_the_data_and_removes_it_afterwards():
    with elevated_calls() as calls:
        powershell.run_elevated("exit 0", {"files": ["C:\\a'b.msi"]})
    (script, data), = calls
    assert data == {"files": ["C:\\a'b.msi"]} and "a'b" not in script
    leftovers = re.findall(r"-LiteralPath '((?:[^']|'')+)'", script)
    assert leftovers and not Path(leftovers[0].replace("''", "'")).exists()


def test_a_declined_prompt_is_recognised():
    declined = subprocess.CompletedProcess([], 1, "", "Start-Process : This command cannot be run due to the "
                                           "error: The operation was canceled by the user.")
    assert powershell.declined(declined)
    assert not powershell.declined(subprocess.CompletedProcess([], 1, "", "Access is denied."))


@pytest.mark.skipif(sys.platform == "win32", reason="checks the refusal elsewhere")
def test_not_run_off_windows():
    with pytest.raises(OSError):
        powershell.run("exit 0")


def test_windows_cleanup_runs_a_fixed_script_with_the_choices_as_data():
    from wick.cleanup import winclean

    with elevated_calls() as calls:
        ok, _msg = winclean.run_system(["installer_orphans", "compact_os"], [r"C:\Windows\Installer\o'k.msp"])
    assert ok
    (script, data), = calls
    assert data == {"keys": ["installer_orphans", "compact_os"], "files": [r"C:\Windows\Installer\o'k.msp"]}
    assert "o'k" not in script and "o''k" not in script                  # the path is data, never code
    assert winclean.script() in script                                   # the same script whatever was chosen
    assert "(Split-Path -Parent $f) -eq $installer" in script and "'\\.ms[ip]$'" in script


def test_virtual_disks_are_compacted_without_a_script_file(tmp_path):
    from wick.cleanup import vdisk
    from wick.cleanup.common import Candidate

    disk = tmp_path / "ext4.vhdx"
    disk.write_bytes(b"x" * 10)
    with elevated_calls() as calls:
        result = vdisk._diskpart([Candidate(disk, 10)], lambda _msg: None)
    assert result[0][1]
    (script, data), = calls
    assert data == {"disks": [str(disk)]} and str(disk) not in script
    assert "| diskpart.exe" in script and "/s" not in script                 # commands on standard input
    assert "-match '\\.vhdx?$'" in script and "Contains('\"')" in script     # each path checked again
