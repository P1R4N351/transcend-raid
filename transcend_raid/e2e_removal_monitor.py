"""Two interrupted removals that monitor must report, on loop devices. Run as root in a disposable virtual machine."""
import json
import multiprocessing
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from unittest.mock import patch

import e2e_loopback_transcendraid as fixture
import transcend_ops as ops
import transcend_remove_resume as resume
import transcendraid as cli


def cut_remove(stage, state_dir, pool):
    """Interrupt the real CLI immediately after the specified durable boundary."""
    if stage == "journal":
        def save_and_cut(directory, name, state):
            original(directory, name, state)
            if state.get("pending_remove", {}).get("phase") == "evacuate":
                os.kill(os.getpid(), signal.SIGKILL)
        original = ops.save_state
        observer = patch.object(ops, "save_state", save_and_cut)
    elif stage == "stop":
        def stop_and_cut(device):
            original(device)
            os.kill(os.getpid(), signal.SIGKILL)
        original = resume.stop_md_zone
        observer = patch.object(resume, "stop_md_zone", stop_and_cut)
    else:
        raise ValueError(f"unknown checkpoint {stage}")
    with observer:
        return cli.main(["--state-dir", state_dir, "--loop-only", "remove", "--pool", pool, "--device", "d0"])


def interrupt(stage, state_dir, pool):
    child = multiprocessing.get_context("spawn").Process(target=cut_remove, args=(stage, state_dir, pool))
    child.start()
    child.join(timeout=600)
    if child.is_alive():
        child.kill()
        child.join(timeout=10)
        raise RuntimeError(f"timed out waiting for {stage}")
    assert child.exitcode == -signal.SIGKILL, (stage, child.exitcode)


def observe(state_dir, pool, command, human=False):
    args = [sys.executable, fixture.CLI, "--state-dir", state_dir, "--loop-only"]
    result = subprocess.run([*args, *([] if human else ["--json"]), command, "--pool", pool],
                            text=True, capture_output=True, timeout=600)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"{command}: {result.stderr}")
    return result.returncode, result.stdout if human else json.loads(result.stdout)


def healthy_checkpoint(state_dir, pool, journal):
    before = journal.read_bytes()
    rc, healthy = observe(state_dir, pool, "monitor")
    text_status = observe(state_dir, pool, "status", human=True)[1]
    expected = f"remove --pool {pool} --device d0"
    s5 = (rc == 1 and healthy["state"] == "PROTECTED" and healthy["action"] == "alert_only"
          and expected in healthy.get("removal_status", "") and expected in text_status)
    assert journal.read_bytes() == before
    print(f"Pending removal on healthy arrays: rc={rc} action={healthy['action']} advice={healthy.get('removal_status')!r}", flush=True)
    return s5


def stopped_checkpoint(state_dir, pool, journal):
    before = journal.read_bytes()
    rc, stopped = observe(state_dir, pool, "monitor")
    text_monitor = observe(state_dir, pool, "monitor", human=True)[1]
    expected = f"reprotect --pool {pool}"
    s3 = (rc == 1 and stopped["action"] == "alert_only" and expected in stopped.get("removal_status", "")
          and expected in text_monitor and "d1" in text_monitor)
    assert (stopped["missing_zones"], stopped["degraded_zones"]) == (1, 0), stopped
    assert journal.read_bytes() == before
    print(f"Pending removal with its zone stopped: rc={rc} action={stopped['action']} advice={stopped.get('removal_status')!r}", flush=True)
    return s3


def main():
    """Recover a real five-drive pool after a member of its sole stopped zone disappears."""
    root = Path(tempfile.mkdtemp(prefix="transcend-e2e-", dir="/var/tmp"))
    pool = f"trtest_removal_{os.getpid()}"
    state_dir, mountpoint = str(root / "state"), str(root / "mnt")
    journal = root / "state" / f"{pool}.json"
    try:
        devices = [fixture.attach_sparse_loop(str(root / f"disk_d{i}.img"), size)
                   for i, size in enumerate((224, 224, 736, 736, 736))]
        initialized = fixture._cli_json(state_dir, ["init", "--pool", pool, "--mountpoint", mountpoint,
            "--redundancy", "sdr", "--min-zone-mib", "192", "--devices", *devices])
        owners = [z["zone_idx"] for z in initialized["zones"] if "d1" in z["members"]]
        assert owners == [0] and len(initialized["zones"]) == 3, owners
        manifest = fixture.write_payloads(mountpoint, 4)
        interrupt("journal", state_dir, pool)
        s5 = healthy_checkpoint(state_dir, pool, journal)
        interrupt("stop", state_dir, pool)
        fixture.sh(["losetup", "--detach", devices[1]])
        fixture.sh(["udevadm", "settle"])
        s3 = stopped_checkpoint(state_dir, pool, journal)
        repaired = fixture._cli_json(state_dir, ["reprotect", "--pool", pool])
        assert repaired["state"] == "PROTECTED" and not repaired["pending_remove"], repaired
        rebuilt = next(z for z in repaired["zones"] if z["zone_idx"] == 0)
        assert set(rebuilt["members"]) == {"d0", "d2", "d3", "d4"}, rebuilt
        fixture.verify_payloads(mountpoint, manifest)
        assert observe(state_dir, pool, "monitor")[1]["action"] == "none"
        print(f"Manual reprotect cleared the journal, preserved the three zones and {len(manifest)} payload hashes.")
        assert s3 and s5, (s3, s5)
    finally:
        fixture._cleanup(str(root), mountpoint, pool)


if __name__ == "__main__":
    main()
