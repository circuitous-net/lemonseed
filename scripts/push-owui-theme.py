#!/usr/bin/python3
"""Push the packaged OWUI theme to a review VM over its serial console.

usage: /usr/bin/python3 scripts/push-owui-theme.py [vmid]

The appliance ships no sshd, so iteration uses vm-test's console machinery.
Theme files are base64'd and streamed into /var/lib/lemonseed/owui-theme;
the OWUI container bind-mounts them straight from there, so a hard browser
reload picks changes up — no rebuild, no container recreate.
"""
import base64
import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "vm_test", REPO / "scripts" / "vm-test.py")
vm_test = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vm_test)

state = json.loads((REPO / "out" / "vm-state.json").read_text())
name = sys.argv[1] if len(sys.argv) > 1 else state["domain"]
src = REPO / "control-plane" / "static" / "owui"

child = vm_test._console_login(name, state["root_password"])


def console_run(command: str, timeout: int = 120):
    """_console_run with a UNIQUE marker: the upstream helper stamps RC<time>,
    so commands sent within one second share markers and a stale echo can
    satisfy expect() early — silently dropping chunks (observed on theme push)."""
    import pexpect, time as _t
    marker = f"PUSHRC{console_run.n}::"
    console_run.n += 1
    child.sendline(f"{command}; echo {marker}$?")
    idx = child.expect([rf"{marker}(\d+)", pexpect.TIMEOUT], timeout=timeout)
    if idx != 0:
        raise RuntimeError(f"console command timed out: {command[:80]}")
    return int(child.match.group(1)), ""


console_run.n = 0

try:
    console_run("mkdir -p /var/lib/lemonseed/owui-theme/fonts "
                "/var/lib/lemonseed/owui-theme/images")
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        b64 = base64.b64encode(p.read_bytes()).decode()
        want = hashlib.md5(p.read_bytes()).hexdigest()
        tmp = "/tmp/theme-" + str(rel).replace("/", "_") + ".b64"
        # The console's canonical input buffer truncates long lines, so send
        # the payload in small appends rather than one heredoc.
        console_run(f"rm -f {tmp}")
        sent = 0
        for i in range(0, len(b64), 900):
            chunk = b64[i:i + 900]
            # QEMU's serial input has no flow control and silently drops bytes
            # under bursts — verify the accumulated size after every append
            # and re-send until it sticks.
            import time as _t
            for attempt in range(4):
                console_run(f"echo -n '{chunk}' >> {tmp}", timeout=60)
                _t.sleep(0.15)
                rc, _ = console_run(f"wc -c < {tmp}")
                if str(sent + len(chunk)) in (child.before or ""):
                    sent += len(chunk)
                    break
            else:
                raise RuntimeError(
                    f"{rel}: chunk at {i} never landed (stuck at {sent})")
        console_run(f"base64 -d {tmp} > /var/lib/lemonseed/owui-theme/{rel} && rm {tmp}")
        rc, _ = console_run(f"md5sum /var/lib/lemonseed/owui-theme/{rel}")
        if want not in child.before:
            raise RuntimeError(
                f"{rel}: md5 mismatch after push (wanted {want}) — "
                f"re-run the script")
        print("pushed", rel, f"({len(b64)} b64 chars, md5 ok)")
finally:
    vm_test._console_close(child)
print("theme pushed; hard-reload the browser to pick it up")
