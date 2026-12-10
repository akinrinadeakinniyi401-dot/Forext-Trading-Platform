import os
import shutil
import subprocess
import time

import pytest

from agent.terminal_manager import TerminalError, TerminalInstance, kill_processes_in_dir


def test_kill_processes_in_dir_only_touches_that_folder(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    for d in (a, b):
        shutil.copy(shutil.which("sleep"), d / "terminal64.exe")
    pa = subprocess.Popen([str(a / "terminal64.exe"), "60"])
    pb = subprocess.Popen([str(b / "terminal64.exe"), "60"])
    time.sleep(0.2)
    assert kill_processes_in_dir(a) == 1
    pa.wait(timeout=5)
    assert pb.poll() is None                       # the other account's terminal is untouched
    pb.kill()


def test_template_required_and_startup_config_lifecycle(tmp_path):
    inst = TerminalInstance(str(tmp_path / "t"), str(tmp_path / "tpl"), "tid1", "MT5", "exness")
    with pytest.raises(TerminalError):
        inst.provision()
    tpl = tmp_path / "tpl" / "MT5_exness"
    tpl.mkdir(parents=True)
    (tpl / "terminal64.exe").write_text("x")
    inst.provision()
    assert (inst.files_dir / "bridge" / "in").is_dir()
    inst.write_startup_config("123", "pw", "Srv")
    assert "Password=pw" in inst.config_path.read_text()
    inst.remove_startup_config()
    assert not inst.config_path.exists()
    with pytest.raises(TerminalError):
        inst.write_startup_config("123", "pw\nInjected=1", "Srv")      # config-injection attempt rejected
    inst.stop(wipe=True)
    assert not inst.dir.exists()
