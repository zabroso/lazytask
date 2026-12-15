#!/usr/bin/env python3
"""lazytask — monitor de recursos para la terminal, al estilo lazydocker.

Dos vistas, como el Administrador de tareas de Windows:
  1. Procesos     → qué consume CPU, memoria, disco y GPU
  2. Rendimiento  → gráficos en vivo de CPU, memoria, discos, red y GPU
"""
from __future__ import annotations

import glob
import os
import platform
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections import defaultdict, deque

import psutil
from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import ContentSwitcher, DataTable, Input, Static

VERSION = "0.1.0"
HIST = 400  # muestras guardadas por métrica

# ───────────────────────────── utilidades ──────────────────────────────


def fmt_bytes(n: float | None, rate: bool = False) -> str:
    if n is None:
        return "-"
    suf = "/s" if rate else ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "B":
                return f"{n:.0f} {unit}{suf}"
            return f"{n:.1f} {unit}{suf}"
        n /= 1024
    return "-"


def fmt_uptime(sec: float) -> str:
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, s = divmod(sec, 60)
    return f"{d}d {h:02d}:{m:02d}:{s:02d}" if d else f"{h:02d}:{m:02d}:{s:02d}"


def level_color(frac: float) -> str:
    if frac < 0.25:
        return "green"
    if frac < 0.60:
        return "yellow"
    if frac < 0.85:
        return "bright_red"
    return "red"


def heat(frac: float) -> str:
    """Estilo de celda según intensidad (como el sombreado de Windows)."""
    if frac < 0.005:
        return "dim"
    if frac < 0.10:
        return ""
    if frac < 0.30:
        return "yellow"
    if frac < 0.60:
        return "bold bright_yellow"
    return "bold red"


SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values, n: int = 12, maxv: float | None = None) -> str:
    vals = list(values)[-n:]
    if not vals:
        return " " * n
    m = maxv if maxv else (max(vals) or 1)
    s = "".join(SPARK[min(7, max(0, int(v / m * 7.999)))] for v in vals)
    return s.rjust(n)


def bar(frac: float, width: int, color: str) -> Text:
    frac = max(0.0, min(1.0, frac))
    full = frac * width
    n = int(full)
    t = Text()
    t.append("█" * n, style=color)
    rest = width - n
    if rest > 0:
        part = " ▏▎▍▌▋▊▉"[int((full - n) * 8)]
        if part != " ":
            t.append(part, style=color)
            rest -= 1
        t.append("░" * rest, style="dim")
    return t


def read_file(path: str, default: str = "") -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


STATUS_ES = {
    "running": "activo",
    "sleeping": "en espera",
    "idle": "inactivo",
    "disk-sleep": "E/S",
    "stopped": "detenido",
    "tracing-stop": "detenido",
    "zombie": "zombie",
    "dead": "muerto",
    "parked": "aparcado",
}

# ──────────────────────────────── GPU ──────────────────────────────────


class GPU:
    kind = "GPU"
    name = "GPU"
    driver = ""
    util_label = "Uso de la GPU"
    has_proc = False

    def sample(self) -> dict:
        return {}


class NvmlGPU(GPU):
    kind = "NVIDIA"
    has_proc = True

    def __init__(self, nv, idx: int):
        self.nv = nv
        self.h = nv.nvmlDeviceGetHandleByIndex(idx)
        name = nv.nvmlDeviceGetName(self.h)
        self.name = name.decode() if isinstance(name, bytes) else name
        try:
            d = nv.nvmlSystemGetDriverVersion()
            self.driver = d.decode() if isinstance(d, bytes) else d
        except Exception:
            pass
        self._last_ts = 0

    def sample(self) -> dict:
        nv, h, s = self.nv, self.h, {}
        try:
            s["util"] = float(nv.nvmlDeviceGetUtilizationRates(h).gpu)
        except Exception:
            pass
        try:
            mi = nv.nvmlDeviceGetMemoryInfo(h)
            s["mem_used"], s["mem_total"] = mi.used, mi.total
        except Exception:
            pass
        try:
            s["temp"] = float(nv.nvmlDeviceGetTemperature(h, nv.NVML_TEMPERATURE_GPU))
        except Exception:
            pass
        try:
            s["power"] = nv.nvmlDeviceGetPowerUsage(h) / 1000.0
        except Exception:
            pass
        try:
            s["fan"] = float(nv.nvmlDeviceGetFanSpeed(h))
        except Exception:
            pass
        pmem: dict[int, int] = {}
        for fn in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
            try:
                for pr in getattr(nv, fn)(h):
                    pmem[pr.pid] = pmem.get(pr.pid, 0) + (pr.usedGpuMemory or 0)
            except Exception:
                pass
        putil: dict[int, float] = {}
        try:
            for smp in nv.nvmlDeviceGetProcessUtilization(h, self._last_ts):
                putil[smp.pid] = max(putil.get(smp.pid, 0.0), float(smp.smUtil))
                self._last_ts = max(self._last_ts, smp.timeStamp)
        except Exception:
            pass
        s["proc_mem"], s["proc_util"] = pmem, putil
        return s


class NvSmiGPU(GPU):
    """Respaldo si no está instalado nvidia-ml-py: usa el comando nvidia-smi."""

    kind = "NVIDIA"
    has_proc = True

    def __init__(self, idx: int, name: str, driver: str):
        self.idx, self.name, self.driver = idx, name, driver

    def _q(self, args):
        out = subprocess.run(["nvidia-smi", "-i", str(self.idx), *args, "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3).stdout
        return [ln.split(", ") for ln in out.strip().splitlines() if ln.strip()]

    def sample(self) -> dict:
        s: dict = {}
        try:
            row = self._q(["--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,fan.speed"])[0]

            def num(x):
                try:
                    return float(x)
                except ValueError:
                    return None

            u, mu, mt, t, p, f = (num(x) for x in row)
            s.update(util=u, temp=t, power=p, fan=f)
            if mu is not None and mt:
                s["mem_used"], s["mem_total"] = mu * 1024**2, mt * 1024**2
        except Exception:
            pass
        try:
            s["proc_mem"] = {int(pid): float(m) * 1024**2 for pid, m in self._q(["--query-compute-apps=pid,used_memory"])}
        except Exception:
            s["proc_mem"] = {}
        return s


class SysfsGPU(GPU):
    """AMD (amdgpu) e Intel (i915 / xe) leyendo /sys/class/drm."""

    def __init__(self, card: str, vendor: str, name: str):
        self.card = card
        self.dev = f"/sys/class/drm/{card}/device"
        self.vendor = vendor
        self.kind = {"0x1002": "AMD", "0x8086": "Intel", "0x10de": "NVIDIA"}.get(vendor, "GPU")
        self.name = name or f"{self.kind} ({card})"
        self.driver = os.path.basename(os.path.realpath(f"{self.dev}/driver")) if os.path.exists(f"{self.dev}/driver") else ""
        self.hwmon = (glob.glob(f"{self.dev}/hwmon/hwmon*") or [None])[0]
        if self.kind == "Intel":
            self.util_label = "Frecuencia actual / máxima (aprox. de carga)"
            base = f"/sys/class/drm/{card}"
            cands = [(f"{base}/gt_act_freq_mhz", f"{base}/gt_max_freq_mhz"),
                     (f"{base}/gt/gt0/rps_act_freq_mhz", f"{base}/gt/gt0/rps_max_freq_mhz")]
            cands += [(p, p.replace("act_freq", "max_freq")) for p in glob.glob(f"{self.dev}/tile0/gt0/freq0/act_freq")]
            self.freq = next(((a, m) for a, m in cands if os.path.exists(a)), None)

    def sample(self) -> dict:
        s: dict = {}
        if self.kind == "Intel":
            if self.freq:
                try:
                    a, m = float(read_file(self.freq[0], "0")), float(read_file(self.freq[1], "0"))
                    s["freq"] = a
                    if m:
                        s["util"] = a / m * 100
                except ValueError:
                    pass
        else:
            v = read_file(f"{self.dev}/gpu_busy_percent")
            if v.isdigit():
                s["util"] = float(v)
            u, t = read_file(f"{self.dev}/mem_info_vram_used"), read_file(f"{self.dev}/mem_info_vram_total")
            if u.isdigit() and t.isdigit():
                s["mem_used"], s["mem_total"] = int(u), int(t)
        if self.hwmon:
            t = read_file(f"{self.hwmon}/temp1_input")
            if t.lstrip("-").isdigit():
                s["temp"] = int(t) / 1000
            for f in ("power1_average", "power1_input"):
                p = read_file(f"{self.hwmon}/{f}")
                if p.isdigit():
                    s["power"] = int(p) / 1e6
                    break
        return s


def _lspci_name(card: str) -> str:
    if not shutil.which("lspci"):
        return ""
    slot = os.path.basename(os.path.realpath(f"/sys/class/drm/{card}/device"))
    try:
        out = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True, timeout=2).stdout.strip()
        return out.split(": ", 1)[1] if ": " in out else ""
    except Exception:
        return ""


def detect_gpus() -> list[GPU]:
    gpus: list[GPU] = []
    have_nvidia = False
    try:
        import pynvml as nv  # paquete: nvidia-ml-py

        nv.nvmlInit()
        for i in range(nv.nvmlDeviceGetCount()):
            gpus.append(NvmlGPU(nv, i))
        have_nvidia = bool(gpus)
    except Exception:
        pass
    if not have_nvidia and shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=index,name,driver_version", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=5).stdout
            for ln in out.strip().splitlines():
                idx, name, drv = [x.strip() for x in ln.split(",")]
                gpus.append(NvSmiGPU(int(idx), name, drv))
            have_nvidia = bool(gpus)
        except Exception:
            pass
    for path in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        card = os.path.basename(path)
        if "-" in card:
            continue  # conectores (card0-HDMI-A-1…)
        vendor = read_file(f"{path}/device/vendor")
        if vendor == "0x10de" and have_nvidia:
            continue
        if vendor in ("0x1002", "0x8086"):
            gpus.append(SysfsGPU(card, vendor, _lspci_name(card)))
    return gpus


# ─────────────────────────── discos y red ──────────────────────────────


def list_disks() -> list[str]:
    try:
        names = sorted(os.listdir("/sys/block"))
    except OSError:
        return sorted((psutil.disk_io_counters(perdisk=True) or {}).keys())
    skip = ("loop", "ram", "zram", "dm-", "sr", "fd", "md", "nbd")
    return [n for n in names if not n.startswith(skip)]


def _base_disks(dev: str) -> set[str]:
    """Para una partición, LUKS o LVM devuelve el/los disco(s) físico(s)."""
    slaves = glob.glob(f"/sys/class/block/{dev}/slaves/*")
    if slaves:
        out: set[str] = set()
        for s in slaves:
            out |= _base_disks(os.path.basename(s))
        return out
    real = os.path.realpath(f"/sys/class/block/{dev}")
    if os.path.exists(os.path.join(real, "partition")):
        return {os.path.basename(os.path.dirname(real))}
    return {dev}


def disk_info(name: str) -> dict:
    base = f"/sys/block/{name}"
    model = read_file(f"{base}/device/model") or read_file(f"{base}/device/name")
    rot = read_file(f"{base}/queue/rotational")
    size = read_file(f"{base}/size")
    return {
        "model": model or "-",
        "type": "HDD" if rot == "1" else ("SSD" if rot == "0" else "-"),
        "size": int(size) * 512 if size.isdigit() else None,
    }


def list_nics() -> list[str]:
    names = list(psutil.net_if_stats().keys())
    phys = [n for n in names if os.path.exists(f"/sys/class/net/{n}/device")]
    if phys:
        return sorted(phys)
    virt = ("lo", "docker", "veth", "br-", "virbr", "vnet", "tun", "tap")
    return sorted(n for n in names if not n.startswith(virt))


def nic_kind(name: str) -> str:
    if os.path.exists(f"/sys/class/net/{name}/wireless") or name.startswith("wl"):
        return "Wi-Fi"
    return "Ethernet"


def cpu_model() -> str:
    for ln in read_file("/proc/cpuinfo").splitlines():
        if ln.startswith("model name"):
            return ln.split(":", 1)[1].strip()
    return platform.processor() or "CPU"


def os_name() -> str:
    for ln in read_file("/etc/os-release").splitlines():
        if ln.startswith("PRETTY_NAME="):
            return ln.split("=", 1)[1].strip('"')
    return platform.system()


def cpu_temp() -> float | None:
    try:
        temps = psutil.sensors_temperatures()
    except Exception:
        return None
    for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "acpitz"):
        for t in temps.get(key, []):
            if not t.label or t.label.startswith(("Package", "Tctl", "Tdie")) or key != "coretemp":
                return t.current
    return None


# ───────────────────────────── recolector ──────────────────────────────


class Collector:
    def __init__(self):
        self.ncpu = psutil.cpu_count() or 1
        self.ncores = psutil.cpu_count(logical=False) or self.ncpu
        self.cpu_name = cpu_model()
        self.gpus = detect_gpus()
        self.disks = list_disks()
        self.disk_meta = {d: disk_info(d) for d in self.disks}
        self.nics = list_nics()
        self.prev_io: dict[int, tuple[int, float]] = {}
        self.prev_disk = psutil.disk_io_counters(perdisk=True) or {}
        self.prev_net = psutil.net_io_counters(pernic=True) or {}
        self.prev_t = time.monotonic()
        psutil.cpu_percent(percpu=True)

    def collect(self) -> dict:
        now = time.monotonic()
        dt = max(1e-3, now - self.prev_t)
        self.prev_t = now
        snap: dict = {"t": now}

        # CPU
        per = psutil.cpu_percent(percpu=True)
        snap["cpu_per"] = per
        snap["cpu"] = sum(per) / len(per) if per else 0.0
        try:
            f = psutil.cpu_freq()
            snap["freq"] = (f.current, f.max) if f else (None, None)
        except Exception:
            snap["freq"] = (None, None)
        snap["load"] = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
        snap["uptime"] = time.time() - psutil.boot_time()
        snap["cpu_temp"] = cpu_temp()

        # Memoria
        snap["mem"] = psutil.virtual_memory()
        snap["swap"] = psutil.swap_memory()

        # Discos
        cur = psutil.disk_io_counters(perdisk=True) or {}
        disks = {}
        for d in self.disks:
            a, b = self.prev_disk.get(d), cur.get(d)
            if not b:
                continue
            if a:
                busy = getattr(b, "busy_time", 0) - getattr(a, "busy_time", 0)
                disks[d] = {
                    "busy": max(0.0, min(100.0, busy / (dt * 1000) * 100)),
                    "r": (b.read_bytes - a.read_bytes) / dt,
                    "w": (b.write_bytes - a.write_bytes) / dt,
                }
            else:
                disks[d] = {"busy": 0.0, "r": 0.0, "w": 0.0}
        self.prev_disk = cur
        parts = defaultdict(list)
        for p in psutil.disk_partitions(all=False):
            if p.fstype in ("squashfs", "") or p.mountpoint.startswith("/snap/"):
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
            except OSError:
                continue
            for d in _base_disks(os.path.basename(os.path.realpath(p.device))):
                parts[d].append((p.mountpoint, p.fstype, u.used, u.total))
        snap["disks"], snap["parts"] = disks, parts

        # Red
        curn = psutil.net_io_counters(pernic=True) or {}
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        nets = {}
        for n in self.nics:
            a, b = self.prev_net.get(n), curn.get(n)
            if not b:
                continue
            ip4 = ip6 = mac = "-"
            for ad in addrs.get(n, []):
                if ad.family == socket.AF_INET:
                    ip4 = ad.address
                elif ad.family == socket.AF_INET6 and ip6 == "-":
                    ip6 = ad.address.split("%")[0]
                elif ad.family == psutil.AF_LINK:
                    mac = ad.address
            st = stats.get(n)
            nets[n] = {
                "rx": (b.bytes_recv - a.bytes_recv) / dt if a else 0.0,
                "tx": (b.bytes_sent - a.bytes_sent) / dt if a else 0.0,
                "rx_total": b.bytes_recv, "tx_total": b.bytes_sent,
                "ip4": ip4, "ip6": ip6, "mac": mac,
                "up": bool(st and st.isup), "speed": st.speed if st else 0,
            }
        self.prev_net = curn
        snap["nets"] = nets

        # GPU
        gsamples = []
        proc_gmem: dict[int, float] = defaultdict(float)
        proc_gutil: dict[int, float] = defaultdict(float)
        for g in self.gpus:
            try:
                s = g.sample()
            except Exception:
                s = {}
            gsamples.append(s)
            for pid, m in s.get("proc_mem", {}).items():
                proc_gmem[pid] += m
            for pid, u in s.get("proc_util", {}).items():
                proc_gutil[pid] = max(proc_gutil[pid], u)
        snap["gpus"] = gsamples

        # Procesos
        procs = []
        seen = set()
        nthreads = 0
        attrs = ["pid", "ppid", "name", "username", "status", "cpu_percent", "memory_info", "num_threads", "io_counters"]
        for p in psutil.process_iter(attrs):
            info = p.info
            pid = info["pid"]
            seen.add(pid)
            io = info.get("io_counters")
            disk = None
            if io is not None:
                tot = io.read_bytes + io.write_bytes
                prev = self.prev_io.get(pid)
                disk = (tot - prev[0]) / (now - prev[1]) if prev and now > prev[1] else 0.0
                self.prev_io[pid] = (tot, now)
            mi = info.get("memory_info")
            th = info.get("num_threads") or 0
            nthreads += th
            procs.append({
                "pid": pid,
                "name": info.get("name") or "?",
                "user": info.get("username") or "?",
                "status": info.get("status") or "",
                "cpu": (info.get("cpu_percent") or 0.0) / self.ncpu,
                "mem": mi.rss if mi else 0,
                "disk": disk,
                "gmem": proc_gmem.get(pid),
                "gpu": proc_gutil.get(pid),
                "threads": th,
                "kthread": pid == 2 or info.get("ppid") == 2,
            })
        for pid in list(self.prev_io):
            if pid not in seen:
                del self.prev_io[pid]
        snap["procs"] = procs
        snap["nthreads"] = nthreads
        return snap


# ────────────────────────────── widgets ────────────────────────────────


class Chart(Widget):
    """Gráfico de área con bloques Unicode, de derecha (ahora) a izquierda."""

    DEFAULT_CSS = "Chart { height: 1fr; min-height: 4; }"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.series: list[float] = []
        self.maxv = 100.0
        self.color = "cyan"
        self.top = "100%"
        self.bottom = "0"

    def set_data(self, series, maxv: float, color: str, top: str, bottom: str = "0") -> None:
        self.series, self.maxv, self.color, self.top, self.bottom = list(series), maxv or 1.0, color, top, bottom
        self.refresh()

    def render(self) -> Text:
        w, h = self.size.width, self.size.height
        axis = max(len(self.top), len(self.bottom)) + 1
        pw = w - axis
        if pw <= 0 or h <= 0:
            return Text("")
        data = self.series[-pw:]
        pad = pw - len(data)
        heights = [None] * pad + [round(max(0.0, min(v, self.maxv)) / self.maxv * h * 8) for v in data]
        grid_rows = {round(h * k / 4) for k in (1, 2, 3)}
        out = Text(no_wrap=True, overflow="crop")
        for row in range(h):
            lab = self.top if row == 0 else (self.bottom if row == h - 1 else "")
            out.append(f"{lab:>{axis - 1}}│", style="dim")
            base = (h - 1 - row) * 8
            run, run_style = [], None
            for i, units in enumerate(heights):
                if units is not None and units - base > 0:
                    rem = units - base
                    ch, st = ("█" if rem >= 8 else SPARK[rem - 1]), self.color
                elif row in grid_rows and i % 2 == 0:
                    ch, st = "·", "dim"
                else:
                    ch, st = " ", "dim"
                if st != run_style and run:
                    out.append("".join(run), style=run_style)
                    run = []
                run_style = st
                run.append(ch)
            if run:
                out.append("".join(run), style=run_style)
            if row < h - 1:
                out.append("\n")
        return out


class SelectList(Widget, can_focus=True):
    """Lista seleccionable de 2 líneas por ítem (como la barra lateral de Windows)."""

    DEFAULT_CSS = "SelectList { height: auto; }"
    BINDINGS = [Binding("up,k", "move(-1)", show=False), Binding("down,j", "move(1)", show=False)]
    index = reactive(0)

    class Changed(Message):
        def __init__(self, key: str):
            super().__init__()
            self.key = key

    def __init__(self, **kw):
        super().__init__(**kw)
        self.items: list[tuple[str, Text, Text]] = []

    @property
    def key(self) -> str | None:
        return self.items[self.index][0] if self.items else None

    def set_items(self, items) -> None:
        old = len(self.items)
        self.items = items
        if self.index >= len(items):
            self.index = max(0, len(items) - 1)
        self.refresh(layout=len(items) != old)

    def action_move(self, d: int) -> None:
        if self.items:
            self.index = (self.index + d) % len(self.items)
            self.post_message(self.Changed(self.key))
            self.refresh()

    def on_click(self, event) -> None:
        i = event.y // 2
        if 0 <= i < len(self.items):
            self.index = i
            self.post_message(self.Changed(self.key))
            self.refresh()

    def render(self) -> Text:
        w = self.size.width or 40
        out = Text(no_wrap=True, overflow="crop")
        for i, (_k, l1, l2) in enumerate(self.items):
            sel = i == self.index
            st = ("bold black on magenta" if self.has_focus else "on bright_black") if sel else ""
            for j, ln in enumerate((l1, l2)):
                t = ln.copy()
                t.pad_right(max(0, w - t.cell_len))
                t.truncate(w)
                if st:
                    t.stylize(st)
                out.append_text(t)
                if not (i == len(self.items) - 1 and j == 1):
                    out.append("\n")
        return out


class ProcTable(DataTable):
    BINDINGS = [
        Binding("c", "sort('cpu')", "CPU", show=False),
        Binding("m", "sort('mem')", "Memoria", show=False),
        Binding("d", "sort('disk')", "Disco", show=False),
        Binding("u", "sort('gpu')", "GPU", show=False),
        Binding("n", "sort('name')", "Nombre", show=False),
        Binding("i", "sort('pid')", "PID", show=False),
        Binding("a", "app.toggle_group", "Agrupar", show=False),
        Binding("t", "app.toggle_kernel", "Kernel", show=False),
        Binding("slash", "app.filter", "Filtrar", show=False),
        Binding("k", "app.kill(15)", "Terminar", show=False),
        Binding("K", "app.kill(9)", "Forzar", show=False),
    ]

    def action_sort(self, key: str) -> None:
        self.app.set_sort(key)


class Confirm(ModalScreen[bool]):
    DEFAULT_CSS = """
    Confirm { align: center middle; background: black 40%; }
    #dlg { width: 64; height: auto; border: solid ansi_red; padding: 1 2; background: ansi_black; }
    """
    BINDINGS = [Binding("y,s,enter", "answer(True)"), Binding("n,escape,q", "answer(False)")]

    def __init__(self, msg: str):
        super().__init__()
        self.msg = msg

    def compose(self) -> ComposeResult:
        d = Static(Text.from_markup(self.msg + "\n\n[b]s[/b]/enter: sí   [b]n[/b]/esc: no"), id="dlg")
        d.border_title = "Confirmar"
        yield d

    def action_answer(self, v: bool) -> None:
        self.dismiss(v)


# ──────────────────────────────── app ──────────────────────────────────


class LazyTask(App):
    TITLE = "lazytask"
    CSS = """
    Screen { background: ansi_default; }
    #body { height: 1fr; }
    #left { width: 46; }
    .panel { border: solid ansi_white; border-title-color: ansi_white; padding: 0 1; background: ansi_default; }
    .panel:focus-within { border: solid ansi_green; border-title-color: ansi_green; }
    #sys { height: auto; }
    #devpanel { height: auto; max-height: 60%; }
    #top { height: 1fr; }
    #main { width: 1fr; }
    #procsum { height: 1; margin-bottom: 1; }
    #filter { height: 1; border: none; padding: 0; margin-bottom: 1; display: none; background: ansi_default; }
    #filter.visible { display: block; }
    ProcTable { height: 1fr; background: ansi_default; scrollbar-size-vertical: 1; }
    ProcTable > .datatable--header { background: ansi_default; color: ansi_green; text-style: bold; }
    ProcTable > .datatable--cursor { background: ansi_bright_black; }
    ProcTable:focus > .datatable--cursor { background: ansi_magenta; color: ansi_black; text-style: bold; }
    ProcTable > .datatable--hover { background: ansi_default; }
    #ptitle { height: 2; }
    .chartbox { border: solid ansi_bright_black; border-title-color: ansi_bright_black; height: 1fr; min-height: 5; }
    #c2box.hidden { display: none; }
    #pextra { height: auto; margin-top: 1; }
    #pdetails { height: auto; margin-top: 1; }
    #status { height: 1; padding: 0 1; }
    """
    BINDINGS = [
        Binding("q,ctrl+c", "quit", "Salir", priority=True),
        Binding("1", "view('procs')", show=False),
        Binding("2", "view('perf')", show=False),
        Binding("p", "view('procs')", show=False),
        Binding("r", "view('perf')", show=False),
        Binding("tab", "toggle_view", show=False, priority=True),
        Binding("plus,equals_sign", "interval(-0.5)", show=False),
        Binding("minus", "interval(0.5)", show=False),
        Binding("escape", "escape", show=False),
    ]

    def __init__(self):
        super().__init__()
        self.col = Collector()
        self.snap: dict | None = None
        self.hist: dict[str, deque] = defaultdict(lambda: deque(maxlen=HIST))
        self.interval = 1.0
        self.sort_key, self.sort_rev = "cpu", True
        self.grouped = True
        self.show_kernel = False
        self.expanded: set[str] = set()
        self.filter_text = ""
        self.view = "procs"
        self._stop = threading.Event()
        self._table_cols: tuple | None = None
        self.has_gpu_col = any(g.has_proc for g in self.col.gpus)

    # ---------- composición ----------
    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            with Vertical(id="left"):
                sys_p = Static(id="sys", classes="panel")
                sys_p.border_title = "Sistema"
                yield sys_p
                with Vertical(id="devpanel", classes="panel") as dp:
                    dp.border_title = "[2]─Rendimiento"
                    yield SelectList(id="devices")
                top = Static(id="top", classes="panel")
                top.border_title = "Mayor consumo"
                yield top
            with Vertical(id="main", classes="panel"):
                with ContentSwitcher(initial="procs", id="switch"):
                    with Vertical(id="procs"):
                        yield Input(placeholder="filtrar por nombre, PID o usuario…  (enter: aplicar, esc: limpiar)", id="filter")
                        yield Static(id="procsum")
                        yield ProcTable(id="table", cursor_type="row", zebra_stripes=False)
                    with Vertical(id="perf"):
                        yield Static(id="ptitle")
                        with Vertical(id="c1box", classes="chartbox"):
                            yield Chart(id="c1")
                        with Vertical(id="c2box", classes="chartbox"):
                            yield Chart(id="c2")
                        yield Static(id="pextra")
                        yield Static(id="pdetails")
        yield Static(id="status")

    def on_mount(self) -> None:
        try:
            self.theme = "textual-ansi"
        except Exception:
            pass
        self.query_one("#table").focus()
        self.update_titles()
        self.run_collector()

    def on_unmount(self) -> None:
        self._stop.set()

    # ---------- recolección en segundo plano ----------
    @work(thread=True, exclusive=True)
    def run_collector(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                snap = self.col.collect()
            except Exception as e:  # nunca botar la UI por un error de lectura
                snap = {"error": str(e)}
            if self._stop.is_set():
                break
            try:
                self.call_from_thread(self.apply, snap)
            except Exception:
                break
            self._stop.wait(max(0.05, self.interval - (time.monotonic() - t0)))

    def apply(self, snap: dict) -> None:
        if "error" in snap:
            self.notify(f"Error leyendo métricas: {snap['error']}", severity="error")
            return
        self.snap = snap
        h = self.hist
        h["cpu"].append(snap["cpu"])
        for i, v in enumerate(snap["cpu_per"]):
            h[f"core{i}"].append(v)
        h["mem"].append(snap["mem"].percent)
        h["swap"].append(snap["swap"].percent)
        for d, v in snap["disks"].items():
            h[f"disk:{d}"].append(v["busy"])
            h[f"diskrw:{d}"].append(v["r"] + v["w"])
        for n, v in snap["nets"].items():
            h[f"rx:{n}"].append(v["rx"])
            h[f"tx:{n}"].append(v["tx"])
        for i, s in enumerate(snap["gpus"]):
            h[f"gpu:{i}"].append(s.get("util") or 0.0)
            if s.get("mem_total"):
                h[f"gpumem:{i}"].append(s["mem_used"] / s["mem_total"] * 100)
        self.render_sys()
        self.render_devices()
        self.render_top()
        if self.view == "procs":
            self.render_procs()
        else:
            self.render_perf()

    # ---------- panel izquierdo ----------
    def render_sys(self) -> None:
        s = self.snap
        g = Table.grid(padding=(0, 1))
        g.add_column(style="dim")
        g.add_column()
        g.add_row("Equipo", socket.gethostname())
        g.add_row("SO", os_name())
        g.add_row("Kernel", platform.release())
        g.add_row("Activo", fmt_uptime(s["uptime"]))
        g.add_row("Carga", " ".join(f"{x:.2f}" for x in s["load"]))
        g.add_row("Procesos", f"{len(s['procs'])} · {s['nthreads']} hilos")
        self.query_one("#sys", Static).update(g)

    def render_devices(self) -> None:
        s, h, items = self.snap, self.hist, []

        def item(key, title, value, spark_key, color, maxv=100.0):
            l1 = Text(title, style="bold")
            l2 = Text("  ")
            l2.append(f"{value:<24}")
            l2.append(sparkline(h[spark_key], 12, maxv), style=color)
            items.append((key, l1, l2))

        fcur = s["freq"][0]
        item("cpu", "CPU", f"{s['cpu']:.0f}%" + (f"  {fcur / 1000:.2f} GHz" if fcur else ""), "cpu",
             level_color(s["cpu"] / 100))
        m = s["mem"]
        item("mem", "Memoria", f"{fmt_bytes(m.total - m.available)} / {fmt_bytes(m.total)} ({m.percent:.0f}%)", "mem",
             level_color(m.percent / 100))
        for i, d in enumerate(self.col.disks):
            v = s["disks"].get(d)
            if v is None:
                continue
            meta = self.col.disk_meta[d]
            item(f"disk:{d}", f"Disco {i} ({d})", f"{meta['type']}  {v['busy']:.0f}%", f"disk:{d}", "green")
        for n in self.col.nics:
            v = s["nets"].get(n)
            if v is None:
                continue
            val = f"↓ {fmt_bytes(v['rx'], True)}  ↑ {fmt_bytes(v['tx'], True)}" if v["up"] else "desconectado"
            item(f"net:{n}", f"{nic_kind(n)} ({n})", val, f"rx:{n}", "magenta", maxv=None)
        for i, (g, gs) in enumerate(zip(self.col.gpus, s["gpus"])):
            u = gs.get("util")
            t = gs.get("temp")
            val = (f"{u:.0f}%" if u is not None else "-") + (f"  {t:.0f} °C" if t is not None else "")
            item(f"gpu:{i}", f"GPU {i} ({g.kind})", val, f"gpu:{i}", "cyan")
        self.query_one("#devices", SelectList).set_items(items)

    def render_top(self) -> None:
        groups = self.group_procs([p for p in self.snap["procs"] if not p["kthread"]])
        groups.sort(key=lambda g: (g["cpu"], g["mem"]), reverse=True)
        total = self.snap["mem"].total
        t = Table.grid(padding=(0, 1), expand=True)
        t.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        t.add_column(justify="right")
        t.add_column(justify="right")
        for g in groups[:12]:
            name = g["name"] + (f" ({g['count']})" if g["count"] > 1 else "")
            t.add_row(name, Text(f"{g['cpu']:.1f}%", style=heat(g["cpu"] / 100) or "white"),
                      Text(fmt_bytes(g["mem"]), style=heat(g["mem"] / total) or "white"))
        self.query_one("#top", Static).update(t)

    # ---------- procesos ----------
    @staticmethod
    def group_key(name: str) -> str:
        return name.split("/")[0] if "/" in name else name

    def group_procs(self, procs) -> list[dict]:
        g: dict[str, dict] = {}
        for p in procs:
            k = self.group_key(p["name"])
            e = g.get(k)
            if e is None:
                e = g[k] = {"name": k, "count": 0, "cpu": 0.0, "mem": 0, "disk": 0.0, "gmem": None, "gpu": None,
                            "threads": 0, "users": set(), "children": []}
            e["count"] += 1
            e["cpu"] += p["cpu"]
            e["mem"] += p["mem"]
            e["disk"] += p["disk"] or 0.0
            e["threads"] += p["threads"]
            if p["gmem"] is not None:
                e["gmem"] = (e["gmem"] or 0) + p["gmem"]
            if p["gpu"] is not None:
                e["gpu"] = (e["gpu"] or 0) + p["gpu"]
            e["users"].add(p["user"])
            e["children"].append(p)
        return list(g.values())

    def _sort_val(self, r):
        k = self.sort_key
        if k == "name":
            return r["name"].lower()
        if k == "pid":
            return r.get("pid", 0)
        if k == "gpu":
            return (r.get("gpu") or 0, r.get("gmem") or 0)
        return r.get(k) or 0

    def _matches(self, p) -> bool:
        f = self.filter_text.lower()
        if p["kthread"] and not self.show_kernel:
            return False
        return not f or f in p["name"].lower() or f in str(p["pid"]) or f in p["user"].lower()

    def _cells(self, r, indent: str = "", label: str | None = None):
        total = self.snap["mem"].total
        name = label if label is not None else r["name"]
        cells = [
            Text(indent + name, no_wrap=True, overflow="ellipsis"),
            Text(str(r["pid"]) if "pid" in r else f"{r['count']}", justify="right", style="dim" if "pid" not in r else ""),
            Text(r["user"] if "user" in r else (next(iter(r["users"])) if len(r["users"]) == 1 else "varios"),
                 no_wrap=True, overflow="ellipsis"),
            Text(STATUS_ES.get(r.get("status", ""), r.get("status", "")) if "pid" in r else ""),
            Text(f"{r['cpu']:.1f}%", justify="right", style=heat(r["cpu"] / 100)),
            Text(fmt_bytes(r["mem"]), justify="right", style=heat(r["mem"] / total)),
            Text(fmt_bytes(r["disk"], True) if r["disk"] is not None else "-", justify="right",
                 style=heat((r["disk"] or 0) / (50 * 1024**2))),
        ]
        if self.has_gpu_col:
            gtxt = []
            if r.get("gpu") is not None:
                gtxt.append(f"{r['gpu']:.0f}%")
            if r.get("gmem"):
                gtxt.append(fmt_bytes(r["gmem"]))
            cells.append(Text(" ".join(gtxt) or "-", justify="right", style=heat((r.get("gpu") or 0) / 100) if r.get("gpu") else ("" if gtxt else "dim")))
        cells.append(Text(str(r["threads"]), justify="right", style="dim"))
        return cells

    def ensure_columns(self) -> None:
        arrow = " ▼" if self.sort_rev else " ▲"
        spec = [("name", "Nombre", 34), ("pid", "PID", 8), ("user", "Usuario", 11), ("status", "Estado", 10),
                ("cpu", "CPU", 8), ("mem", "Memoria", 10), ("disk", "Disco", 11)]
        if self.has_gpu_col:
            spec.append(("gpu", "GPU", 14))
        spec.append(("threads", "Hilos", 6))
        sig = (self.sort_key, self.sort_rev, self.grouped)
        if sig == self._table_cols:
            return
        t = self.query_one("#table", ProcTable)
        t.clear(columns=True)
        for key, label, w in spec:
            if key == "pid" and self.grouped:
                label = "PID / n"
            lab = label + (arrow if key == self.sort_key else "")
            t.add_column(Text(lab, justify="left" if key in ("name", "user", "status") else "right"), key=key, width=w)
        self._table_cols = sig

    def render_procs(self) -> None:
        s = self.snap
        if s is None:
            return
        m = s["mem"]
        summ = Text()
        summ.append(f" CPU {s['cpu']:.0f}% ", style=f"bold reverse {level_color(s['cpu'] / 100)}")
        summ.append("  ")
        summ.append(f" Memoria {m.percent:.0f}% ", style=f"bold reverse {level_color(m.percent / 100)}")
        summ.append(f" {fmt_bytes(m.total - m.available)} / {fmt_bytes(m.total)}  ", style="dim")
        busy = max((v["busy"] for v in s["disks"].values()), default=0)
        summ.append(f" Disco {busy:.0f}% ", style=f"bold reverse {level_color(busy / 100)}")
        summ.append("  ")
        for i, gs in enumerate(s["gpus"]):
            if gs.get("util") is not None:
                summ.append(f" GPU{i} {gs['util']:.0f}% ", style=f"bold reverse {level_color(gs['util'] / 100)}")
                summ.append("  ")
        procs = [p for p in s["procs"] if self._matches(p)]
        summ.append(f"{len(procs)} procesos" + (f" (filtro: '{self.filter_text}')" if self.filter_text else ""), style="dim")
        self.query_one("#procsum", Static).update(summ)

        rows = []
        if self.grouped:
            groups = self.group_procs(procs)
            groups.sort(key=self._sort_val, reverse=self.sort_rev)
            for g in groups:
                gk = f"g:{g['name']}"
                if g["count"] == 1:
                    p = g["children"][0]
                    rows.append((f"p:{p['pid']}", self._cells(p, "  ")))
                    continue
                open_ = gk in self.expanded or bool(self.filter_text)
                rows.append((gk, self._cells(g, label=f"{'▾' if open_ else '▸'} {g['name']} ({g['count']})")))
                if open_:
                    for c in sorted(g["children"], key=self._sort_val, reverse=self.sort_rev):
                        rows.append((f"p:{c['pid']}", self._cells(c, "    └ ")))
        else:
            for p in sorted(procs, key=self._sort_val, reverse=self.sort_rev):
                rows.append((f"p:{p['pid']}", self._cells(p)))

        self.ensure_columns()
        t = self.query_one("#table", ProcTable)
        cur_key = self.current_row_key()
        old_row, sy = t.cursor_row, t.scroll_y
        t.clear()
        for key, cells in rows:
            t.add_row(*cells, key=key)
        keys = [k for k, _ in rows]
        idx = keys.index(cur_key) if cur_key in keys else min(old_row, len(keys) - 1)
        if idx >= 0:
            t.move_cursor(row=idx, animate=False, scroll=False)
        t.scroll_to(y=sy, animate=False, immediate=True)

    def current_row_key(self) -> str | None:
        t = self.query_one("#table", ProcTable)
        if t.row_count == 0:
            return None
        try:
            return t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        except Exception:
            return None

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        k = event.row_key.value
        if k and k.startswith("g:"):
            self.expanded ^= {k}
            self.render_procs()

    def set_sort(self, key: str) -> None:
        if self.sort_key == key:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_key, self.sort_rev = key, key not in ("name", "pid")
        self.render_procs()
        self.update_titles()

    def action_toggle_group(self) -> None:
        self.grouped = not self.grouped
        self.notify("Agrupado por nombre" if self.grouped else "Lista plana de procesos", timeout=1.5)
        self.render_procs()

    def action_toggle_kernel(self) -> None:
        self.show_kernel = not self.show_kernel
        self.notify("Mostrando hilos del kernel" if self.show_kernel else "Hilos del kernel ocultos", timeout=1.5)
        self.render_procs()

    def action_filter(self) -> None:
        inp = self.query_one("#filter", Input)
        inp.add_class("visible")
        inp.focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.filter_text = event.value.strip()
        self.render_procs()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if not self.filter_text:
            event.input.remove_class("visible")
        self.query_one("#table").focus()

    def action_escape(self) -> None:
        inp = self.query_one("#filter", Input)
        if inp.has_focus or self.filter_text:
            inp.value = ""
            self.filter_text = ""
            inp.remove_class("visible")
            self.query_one("#table").focus()
            self.render_procs()

    def action_kill(self, sig: int) -> None:
        if self.view != "procs" or not self.snap:
            return
        k = self.current_row_key()
        if not k:
            return
        if k.startswith("g:"):
            name = k[2:]
            pids = [p["pid"] for p in self.snap["procs"] if self.group_key(p["name"]) == name]
            what = f"[b]{name}[/b] ({len(pids)} procesos)"
        else:
            pid = int(k[2:])
            name = next((p["name"] for p in self.snap["procs"] if p["pid"] == pid), "?")
            pids = [pid]
            what = f"[b]{name}[/b] (PID {pid})"
        verb = "Forzar cierre (SIGKILL) de" if sig == 9 else "Terminar (SIGTERM)"

        def done(ok: bool | None) -> None:
            if not ok:
                return
            fails = 0
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    fails += 1
            if fails:
                self.notify(f"Permiso denegado en {fails} proceso(s). Ejecuta con sudo para cerrar procesos de otros usuarios.",
                            severity="error", timeout=5)
            else:
                self.notify(f"Señal {sig} enviada a {name}", timeout=2)

        self.push_screen(Confirm(f"{verb} {what}?"), done)

    # ---------- rendimiento ----------
    def render_perf(self) -> None:
        s = self.snap
        if s is None:
            return
        key = self.query_one("#devices", SelectList).key or "cpu"
        c1, c2 = self.query_one("#c1", Chart), self.query_one("#c2", Chart)
        b1, b2 = self.query_one("#c1box"), self.query_one("#c2box")
        title, extra, det = self.query_one("#ptitle", Static), self.query_one("#pextra", Static), self.query_one("#pdetails", Static)
        h = self.hist
        width = max(40, self.query_one("#perf").size.width)

        def grid(rows):
            g = Table.grid(padding=(0, 2))
            for _ in range(len(rows[0]) // 2):
                g.add_column(style="dim")
                g.add_column(style="bold")
            for r in rows:
                g.add_row(*[str(x) for x in r])
            return g

        def head(name, sub):
            t = Text()
            t.append(name, style="bold green")
            t.append("   " + sub, style="dim")
            return t

        b2.set_class(False, "hidden")
        if key == "cpu":
            title.update(head("CPU", self.col.cpu_name))
            b1.border_title = "% de uso"
            c1.set_data(h["cpu"], 100, "cyan", "100%")
            b2.add_class("hidden")
            per = s["cpu_per"]
            cols = max(1, width // 24)
            g = Table.grid(padding=(0, 2))
            for _ in range(cols):
                g.add_column()
            cells = []
            for i, v in enumerate(per):
                t = Text(f"{i:>3} ", style="dim")
                t.append_text(bar(v / 100, 12, level_color(v / 100)))
                t.append(f" {v:3.0f}%")
                cells.append(t)
            for r in range(0, len(cells), cols):
                row = cells[r:r + cols]
                g.add_row(*(row + [Text("")] * (cols - len(row))))
            extra.update(g)
            fcur, fmax = s["freq"]
            temp = s["cpu_temp"]
            det.update(grid([
                ("Uso", f"{s['cpu']:.0f}%", "Velocidad", f"{fcur / 1000:.2f} GHz" if fcur else "-",
                 "Velocidad máx.", f"{fmax / 1000:.2f} GHz" if fmax else "-"),
                ("Procesos", len(s["procs"]), "Subprocesos", s["nthreads"], "Tiempo activo", fmt_uptime(s["uptime"])),
                ("Núcleos", self.col.ncores, "Procesadores lógicos", self.col.ncpu,
                 "Temperatura", f"{temp:.0f} °C" if temp is not None else "-"),
                ("Carga 1/5/15", " ".join(f"{x:.2f}" for x in s["load"]), "", "", "", ""),
            ]))
        elif key == "mem":
            m, sw = s["mem"], s["swap"]
            title.update(head("Memoria", fmt_bytes(m.total)))
            b1.border_title = "Uso de memoria"
            c1.set_data(h["mem"], 100, "magenta", fmt_bytes(m.total))
            b2.border_title = "Swap"
            if sw.total:
                c2.set_data(h["swap"], 100, "yellow", fmt_bytes(sw.total))
            else:
                b2.add_class("hidden")
            used = m.total - m.available
            cache = getattr(m, "cached", 0) + getattr(m, "buffers", 0)
            free = m.free
            w = max(20, width - 4)
            comp = Text("Composición  ", style="dim")
            bw = w - 13
            a = int(used / m.total * bw)
            b = int(min(cache, m.total - used) / m.total * bw)
            comp.append("█" * a, style="magenta")
            comp.append("▓" * b, style="blue")
            comp.append("░" * max(0, bw - a - b), style="dim")
            comp.append("\n             ")
            comp.append("█ en uso  ", style="magenta")
            comp.append("▓ caché/búferes (liberable)  ", style="blue")
            comp.append("░ libre", style="dim")
            extra.update(comp)
            det.update(grid([
                ("En uso", fmt_bytes(used), "Disponible", fmt_bytes(m.available), "Total", fmt_bytes(m.total)),
                ("Caché/búferes", fmt_bytes(cache), "Libre", fmt_bytes(free),
                 "Compartida", fmt_bytes(getattr(m, "shared", 0))),
                ("Swap en uso", f"{fmt_bytes(sw.used)} / {fmt_bytes(sw.total)}", "Swap %", f"{sw.percent:.0f}%", "", ""),
            ]))
        elif key.startswith("disk:"):
            d = key[5:]
            v = s["disks"].get(d, {"busy": 0, "r": 0, "w": 0})
            meta = self.col.disk_meta.get(d, {})
            title.update(head(f"Disco ({d})", f"{meta.get('model', '-')}  ·  {meta.get('type', '-')}"))
            b1.border_title = "Tiempo activo"
            c1.set_data(h[f"disk:{d}"], 100, "green", "100%")
            rw = list(h[f"diskrw:{d}"])
            mx = max(rw[-200:] or [1]) or 1
            b2.border_title = "Velocidad de transferencia (lectura + escritura)"
            c2.set_data(rw, mx, "bright_green", fmt_bytes(mx, True))
            t = Table.grid(padding=(0, 2))
            t.add_column(style="bold")
            t.add_column(style="dim")
            t.add_column()
            t.add_column(justify="right")
            for mp, fs, used, tot in s["parts"].get(d, []):
                t.add_row(mp, fs, bar(used / tot if tot else 0, 24, level_color(used / tot if tot else 0)),
                          f"{fmt_bytes(used)} / {fmt_bytes(tot)}")
            extra.update(t if t.row_count else Text("Sin particiones montadas", style="dim"))
            det.update(grid([
                ("Tiempo activo", f"{v['busy']:.0f}%", "Lectura", fmt_bytes(v["r"], True),
                 "Escritura", fmt_bytes(v["w"], True)),
                ("Capacidad", fmt_bytes(meta.get("size")), "Tipo", meta.get("type", "-"), "Modelo", meta.get("model", "-")),
            ]))
        elif key.startswith("net:"):
            n = key[4:]
            v = s["nets"].get(n)
            if not v:
                return
            title.update(head(nic_kind(n), n))
            rx, tx = list(h[f"rx:{n}"]), list(h[f"tx:{n}"])
            mx = max(rx[-200:] + tx[-200:] + [1024])
            b1.border_title = "Recepción ↓"
            c1.set_data(rx, mx, "magenta", fmt_bytes(mx, True))
            b2.border_title = "Envío ↑"
            c2.set_data(tx, mx, "yellow", fmt_bytes(mx, True))
            extra.update("")
            det.update(grid([
                ("Recibiendo", fmt_bytes(v["rx"], True), "Enviando", fmt_bytes(v["tx"], True),
                 "Estado", "conectado" if v["up"] else "desconectado"),
                ("Dirección IPv4", v["ip4"], "Dirección IPv6", v["ip6"], "MAC", v["mac"]),
                ("Total recibido", fmt_bytes(v["rx_total"]), "Total enviado", fmt_bytes(v["tx_total"]),
                 "Velocidad enlace", f"{v['speed']} Mbps" if v["speed"] else "-"),
            ]))
        elif key.startswith("gpu:"):
            i = int(key[4:])
            g, gs = self.col.gpus[i], s["gpus"][i]
            title.update(head(f"GPU {i}", g.name))
            b1.border_title = g.util_label
            c1.set_data(h[f"gpu:{i}"], 100, "cyan", "100%")
            if gs.get("mem_total"):
                b2.border_title = "Memoria dedicada de GPU"
                c2.set_data(h[f"gpumem:{i}"], 100, "blue", fmt_bytes(gs["mem_total"]))
            else:
                b2.add_class("hidden")
            pm = gs.get("proc_mem") or {}
            pu = gs.get("proc_util") or {}
            names = {p["pid"]: p["name"] for p in s["procs"]}
            if pm or pu:
                t = Table(box=None, padding=(0, 2), header_style="bold green", show_edge=False)
                t.add_column("Proceso")
                t.add_column("PID", justify="right")
                t.add_column("Uso", justify="right")
                t.add_column("Memoria GPU", justify="right")
                pids = sorted(set(pm) | set(pu), key=lambda x: (pu.get(x, 0), pm.get(x, 0)), reverse=True)
                for pid in pids[:8]:
                    t.add_row(names.get(pid, "?"), str(pid), f"{pu[pid]:.0f}%" if pid in pu else "-",
                              fmt_bytes(pm.get(pid)) if pid in pm else "-")
                extra.update(t)
            elif not g.has_proc:
                extra.update(Text("Uso por proceso no disponible para esta GPU.", style="dim"))
            else:
                extra.update(Text("Ningún proceso usando la GPU.", style="dim"))
            u, temp, pw, fan = gs.get("util"), gs.get("temp"), gs.get("power"), gs.get("fan")
            det.update(grid([
                ("Uso", f"{u:.0f}%" if u is not None else "-", "Temperatura", f"{temp:.0f} °C" if temp is not None else "-",
                 "Consumo", f"{pw:.0f} W" if pw is not None else "-"),
                ("Memoria", f"{fmt_bytes(gs.get('mem_used'))} / {fmt_bytes(gs.get('mem_total'))}" if gs.get("mem_total") else "-",
                 "Ventilador", f"{fan:.0f}%" if fan is not None else "-", "Controlador", g.driver or "-"),
            ]))

    # ---------- navegación ----------
    def on_select_list_changed(self, _event) -> None:
        self.render_perf()

    def on_descendant_focus(self, event) -> None:
        wid = event.widget.id
        new = "perf" if wid == "devices" else ("procs" if wid in ("table", "filter") else self.view)
        if new != self.view:
            self.view = new
            self.query_one("#switch", ContentSwitcher).current = new
            if self.snap:
                self.render_procs() if new == "procs" else self.render_perf()
        self.update_titles()

    def action_view(self, v: str) -> None:
        self.query_one("#devices" if v == "perf" else "#table").focus()

    def action_toggle_view(self) -> None:
        self.action_view("perf" if self.view == "procs" else "procs")

    def action_interval(self, d: float) -> None:
        self.interval = min(5.0, max(0.5, self.interval + d))
        self.notify(f"Actualización cada {self.interval:.1f} s", timeout=1.5)
        self.update_titles()

    def update_titles(self) -> None:
        main = self.query_one("#main")
        on, off = "green", "white"
        p_on = self.view == "procs"
        main.border_title = (f"[{on if p_on else off}][1]─Procesos[/] - "
                             f"[{off if p_on else on}][2]─Rendimiento[/]")
        k = lambda x: f"[bold cyan]{x}[/]"
        if p_on:
            orden = {"cpu": "CPU", "mem": "memoria", "disk": "disco", "gpu": "GPU", "name": "nombre", "pid": "PID"}[self.sort_key]
            msg = (f"{k('↑↓')}: navegar, {k('enter')}: expandir, {k('/')}: filtrar, "
                   f"{k('c m d u n i')}: ordenar ({orden}), {k('a')}: agrupar, {k('t')}: kernel, {k('k')}: terminar, "
                   f"{k('K')}: forzar, {k('tab')}: rendimiento, {k('q')}: salir")
        else:
            msg = (f"{k('↑↓')}: elegir dispositivo, {k('tab')}: procesos, "
                   f"{k('+/-')}: intervalo ({self.interval:.1f}s), {k('q')}: salir")
        st = Table.grid(expand=True)
        st.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        st.add_column(justify="right")
        st.add_row(Text.from_markup(f"[blue]{msg}[/]"), Text(f"lazytask {VERSION}", style="green"))
        self.query_one("#status", Static).update(st)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="lazytask", description="Monitor de procesos y rendimiento estilo lazydocker.")
    ap.add_argument("-i", "--interval", type=float, default=1.0, help="segundos entre actualizaciones (0.5–5)")
    ap.add_argument("--version", action="version", version=f"lazytask {VERSION}")
    args = ap.parse_args()
    app = LazyTask()
    app.interval = min(5.0, max(0.5, args.interval))
    app.run()


if __name__ == "__main__":
    main()
