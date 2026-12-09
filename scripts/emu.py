"""Safe isolated Brawl Online Dolphin runner for Project+ 3.2.1 lag-test development and probes.

usage: emu.py boot-check
       emu.py run
       emu.py memdump [--p1 NAME] [--cpu NAME] [--stage NAME] [--out PREFIX] [--mem1-bin PATH]
       emu.py probe SCRIPT [ARGS...]

Reads machine paths from local.mk (overridable via environment variables).
Unattended runs enforce:
  - isolated sandbox Dolphin binary at below-normal priority
  - WiiSDCardEnableFolderSync = False, WiiSDCardAllowWrites = False (boots SD_IMAGE directly)
  - SIDevice0..3 strictly in {0, 6} + SDL_JOYSTICK_HIDAPI_GAMECUBE = 0 (never opens GC/Lossless adapter)
  - Online/NetPlay UPnP disabled
  - EMU_HOLD_FILE respected
  - Only the Dolphin process launched by this script is ever terminated.
"""
import argparse
import contextlib
import ctypes
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import time

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from harness import Emu, Harness, HarnessError, Timeout, free_port, rotated_log_path  # noqa: E402
import memdump  # noqa: E402
import nav  # noqa: E402

SI_NONE, SI_STANDARD, SI_ADAPTER = 0, 6, 12

DOLPHIN_INI = {
    "Analytics": {"Enabled": "False", "PermissionAsked": "True"},
    "AutoUpdate": {"CheckForUpdates": "False"},
    "Interface": {"ConfirmStop": "False"},
    "Display": {"Fullscreen": "False"},
    "Online": {"UPnP": "False", "OfflineInputDelay": "0"},
    "NetPlay": {"UseUPNP": "False"},
    "Core": {
        "WiiSDCard": "True",
        "WiiSDCardEnableFolderSync": "False",
        "WiiSDCardAllowWrites": "False",
    },
}
GFX_INI = {"Settings": {"ShaderCompilationMode": "0"}}
LOGGER_INI = {
    "Options": {
        "WriteToFile": "True",
        "WriteToConsole": "False",
        "WriteToWindow": "False",
        "Verbosity": "4",
    },
    "Logs": {
        "OSREPORT": "True",
        "OSREPORT_HLE": "True",
        "BOOT": "True",
        "MASTER": "True",
        "COMMON": "True",
        "CORE": "True",
        "IOS_SD": "False",
    },
}

QUIET_ARGS = [
    "-b", "--render",
    "-C", "Dolphin.DSP.Backend=No Audio Output",
    "-C", "Dolphin.DSP.Muted=True",
    "-C", "Dolphin.Interface.UsePanicHandlers=False",
    "-C", "Dolphin.Core.SIDevice0=6",
    "-C", "Dolphin.Input.BackgroundInput=False",
]


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def load_local_mk(path=None):
    vals = {}
    mk = path or os.path.join(ROOT, "local.mk")
    if os.path.isfile(mk):
        with open(mk, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = re.match(r"^([A-Za-z0-9_]+)\s*(?::=|\?=|=)\s*(.*)$", s)
                if m:
                    vals[m.group(1)] = m.group(2).strip()
    return vals


CFG = load_local_mk()


def cfg(name, default="", required=True):
    val = os.environ.get(name, "").strip() or CFG.get(name, "").strip() or default
    if required and not val:
        die(f"{name} is not set (check local.mk)")
    return val


def cfg_file(name):
    p = cfg(name)
    if not os.path.isabs(p):
        p = os.path.join(ROOT, p)
    if not os.path.isfile(p):
        die(f"{name} does not exist: {p}")
    return os.path.abspath(p)


def update_ini(path, values):
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    pending = {s: dict(kv) for s, kv in values.items()}
    out, section = [], None

    def flush(sec):
        for k, v in pending.pop(sec, {}).items():
            out.append(f"{k} = {v}")

    for line in lines:
        m = re.match(r"\s*\[(.+)\]\s*$", line)
        if m:
            flush(section)
            section = m.group(1)
            out.append(line)
            continue
        m = re.match(r"\s*([^=]+?)\s*=", line)
        if m and section in pending and m.group(1) in pending[section]:
            out.append(f"{m.group(1)} = {pending[section].pop(m.group(1))}")
            continue
        out.append(line)
    flush(section)
    for sec in list(pending):
        out.append(f"[{sec}]")
        flush(sec)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")


def read_ini_value(path, section, key):
    current = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*\[(.+)\]\s*$", line)
                if m:
                    current = m.group(1)
                    continue
                m = re.match(r"\s*([^=]+?)\s*=\s*(.*?)\s*$", line)
                if m and current == section and m.group(1) == key:
                    return m.group(2)
    return None


def check_free_memory_mb(min_mb=1024):
    if os.name != "nt":
        return
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        avail_mb = st.ullAvailPhys // (1024 * 1024)
        if avail_mb < min_mb:
            die(f"refusing to start emulator: only {avail_mb} MiB free RAM (need >= {min_mb} MiB)")


def low_priority():
    flag = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", None)
    if os.name == "nt" and flag is not None:
        return {"creationflags": flag}
    return {}


def check_pads(ini_path, args):
    for port in range(4):
        v = read_ini_value(ini_path, "Core", f"SIDevice{port}")
        if v not in (str(SI_NONE), str(SI_STANDARD)):
            die(f"{ini_path}: [Core] SIDevice{port} is {v!r}; unattended run must not open GC adapter")
    gc_hint = read_ini_value(ini_path, "SDL_Hints", "SDL_JOYSTICK_HIDAPI_GAMECUBE")
    if gc_hint != "0":
        die(f"{ini_path}: [SDL_Hints] SDL_JOYSTICK_HIDAPI_GAMECUBE is {gc_hint!r}; must be 0")
    for a in args:
        m = re.match(r"Dolphin\.Core\.SIDevice\d=(\d+)$", a)
        if m and int(m.group(1)) not in (SI_NONE, SI_STANDARD):
            die(f"override {a} would open GC adapter")


def prepare(pads=None):
    dolphin = cfg_file("DOLPHIN")
    launcher = cfg_file("LAUNCHER_DOL")
    iso = cfg_file("BRAWL_ISO")
    sd_image = cfg_file("SD_IMAGE")
    user = cfg("DOLPHIN_USER")
    if not os.path.isabs(user):
        user = os.path.join(ROOT, user)
    user = os.path.abspath(user)

    ini = {s: dict(kv) for s, kv in DOLPHIN_INI.items()}
    ini["Core"]["DefaultISO"] = iso
    ini.setdefault("General", {}).update({"WiiSDCardPath": sd_image, "WiiSDCardSyncFolder": ""})
    if pads is not None:
        ini["Core"].update({f"SIDevice{i}": str(v) for i, v in enumerate(pads)})
        ini.setdefault("SDL_Hints", {})["SDL_JOYSTICK_HIDAPI_GAMECUBE"] = "0"

    update_ini(os.path.join(user, "Config", "Dolphin.ini"), ini)
    update_ini(os.path.join(user, "Config", "Logger.ini"), LOGGER_INI)
    update_ini(os.path.join(user, "Config", "GFX.ini"), GFX_INI)

    seed = cfg("NAND_SEED", required=False)
    marker = os.path.join(user, "Wii", ".nand-seeded")
    if seed and not os.path.exists(marker):
        if not os.path.isdir(seed):
            die(f"NAND_SEED is not a folder: {seed}")
        shutil.copytree(seed, os.path.join(user, "Wii"), dirs_exist_ok=True)
        with open(marker, "w", encoding="utf-8") as f:
            f.write("seeded\n")
        print(f"seeded NAND from {seed}")

    return dolphin, user, ["-u", user, "-e", launcher]


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=15)


def stop_via_harness(harness, proc):
    if proc.poll() is None and harness.sock is not None:
        try:
            harness.call("quit")
            proc.wait(timeout=15)
        except (OSError, HarnessError, ValueError, subprocess.TimeoutExpired):
            pass
    harness.close()
    stop(proc)


@contextlib.contextmanager
def harness_run(backend="Null", extra_args=(), four_pads=False, speed="0", deterministic=False):
    hold = cfg("EMU_HOLD_FILE", required=False)
    if hold and os.path.exists(hold):
        die(f"emulators are on hold ({hold} exists)")
    check_free_memory_mb()
    pads = [SI_STANDARD] * 4 if four_pads else [SI_STANDARD, SI_NONE, SI_NONE, SI_NONE]
    port = int(cfg("HARNESS_PORT", required=False) or free_port())
    dolphin, user, args = prepare(pads=pads)
    shots = cfg("SCREENSHOT_DIR", default=os.path.join(user, "ScreenShots"), required=False)
    if not os.path.isabs(shots):
        shots = os.path.join(ROOT, shots)
    log_path = os.path.join(user, "Logs", "dolphin.log")
    for old in (log_path, rotated_log_path(log_path)):
        if os.path.exists(old):
            os.remove(old)

    run_args = list(QUIET_ARGS)
    if four_pads:
        run_args += ["-C", "Dolphin.Core.SIDevice1=6", "-C", "Dolphin.Core.SIDevice2=6", "-C", "Dolphin.Core.SIDevice3=6"]
    if deterministic:
        run_args += ["-C", "Dolphin.Core.CPUThread=False"]
    run_args += list(extra_args) + ["-C", f"Dolphin.Core.EmulationSpeed={float(speed):g}", "-v", backend, "--harness-port", str(port)]
    cmd = [dolphin] + args + run_args
    check_pads(os.path.join(user, "Config", "Dolphin.ini"), cmd)

    print("launching:", subprocess.list2cmdline(cmd))
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **low_priority())
    print(f"Dolphin pid {proc.pid} (port {port})")
    harness = Harness(port)
    try:
        if not harness.connect(proc, 120):
            raise HarnessError("could not connect to Dolphin harness")
        emu = Emu(harness, log_path, shots)
        emu.wait_running(proc, 300)
        yield proc, emu
    finally:
        stop_via_harness(harness, proc)


def cmd_run():
    dolphin, user, args = prepare(pads=None)
    cmd = [dolphin] + args
    print("launching:", subprocess.list2cmdline(cmd))
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        stop(proc)
        return 130


def cmd_boot_check():
    t0 = time.monotonic()
    with harness_run(backend="Null") as (_, emu):
        nav.boot_to_training_css(emu)
        name, seq, _ = nav.scene(emu)
        p1 = nav.css_area(emu, 0)
        cpu = nav.css_area(emu, 1)
        print(f"boot-check: PASS in {time.monotonic() - t0:.1f}s (scene={name}/{seq}, "
              f"p1_char={p1['character']:#x}, cpu_char={cpu['character']:#x})")
    return 0


def cmd_memdump(args):
    out_prefix = args.out
    if not os.path.isabs(out_prefix):
        out_prefix = os.path.join(ROOT, out_prefix)
    t0 = time.monotonic()
    with harness_run(backend="Null") as (_, emu):
        nav.boot_to_training_css(emu)
        nav.start_training_match(emu, args.p1, args.cpu, stage=args.stage)
        emu.h.call("pause")
        memdump.capture(emu, out_prefix)
        if args.mem1_bin:
            mb = args.mem1_bin if os.path.isabs(args.mem1_bin) else os.path.join(ROOT, args.mem1_bin)
            shutil.copyfile(out_prefix + ".mem1", mb)
            print(f"updated {mb}")
        print(f"memdump: captured {out_prefix}.mem1/.mem2 in {time.monotonic() - t0:.1f}s "
              f"({args.p1} vs {args.cpu} on {args.stage})")
    return 0


def cmd_probe(args):
    script = os.path.abspath(args.script)
    if not os.path.isfile(script):
        die(f"probe script not found: {script}")
    spec = importlib.util.spec_from_file_location("pplus_probe", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not hasattr(mod, "run"):
        die(f"{script} must define run(emu, argv)")
    backend = getattr(mod, "VIDEO_BACKEND", args.backend)
    four_pads = getattr(mod, "FOUR_PADS", args.four_pads)
    deterministic = getattr(mod, "DETERMINISTIC", args.deterministic)
    with harness_run(backend=backend, four_pads=four_pads, deterministic=deterministic) as (_, emu):
        res = mod.run(emu, args.probe_args)
    return 0 if res is None else int(res)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("boot-check")
    sub.add_parser("run")

    s = sub.add_parser("memdump")
    s.add_argument("--p1", default="mario")
    s.add_argument("--cpu", default="fox")
    s.add_argument("--stage", default="final_destination")
    s.add_argument("--out", default="dumps/match")
    s.add_argument("--mem1-bin", default="")

    s = sub.add_parser("probe")
    s.add_argument("script")
    s.add_argument("--backend", default="Null")
    s.add_argument("--four-pads", action="store_true")
    s.add_argument("--deterministic", action="store_true")
    s.add_argument("probe_args", nargs=argparse.REMAINDER)

    args = p.parse_args()
    if args.cmd == "boot-check":
        return cmd_boot_check()
    if args.cmd == "run":
        return cmd_run()
    if args.cmd == "memdump":
        return cmd_memdump(args)
    if args.cmd == "probe":
        return cmd_probe(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
