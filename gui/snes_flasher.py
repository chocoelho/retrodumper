#!/usr/bin/env python3
"""Tkinter GUI frontend for flashing and dumping SNES LoROM/HiROM cartridges via retrodump."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
import zlib

MAPPERS: list[tuple[int, str]] = [
    (1, "1 - LoROM (HK-099 / standard)"),
    (2, "2 - HiROM"),
    (3, "3 - ExHiROM"),
    (4, "4 - Derby Stallion 96"),
    (5, "5 - SPC7110"),
    (6, "6 - S-DD1"),
    (7, "7 - CX4"),
    (8, "8 - Homebrew V1 Simple (Gamebank)"),
]

MAPPER_NAMES: dict[int, str] = {
    1: "LoROM",
    2: "HiROM",
    3: "ExHiROM",
    4: "Derby96",
    5: "SPC7110",
    6: "S-DD1",
    7: "CX4",
    8: "Homebrew V1",
}

PROGRESS_RE = re.compile(r"^PROGRESS\s+(\w+)\s+(\d+)\s+(\d+)\s*$")


@dataclass(frozen=True)
class RomAnalysis:
    path: Path
    raw_size: int
    clean_size: int
    has_copier_header: bool
    title: str
    mapper_id: int
    mapper_name: str
    fast_rom: bool
    map_mode: int
    chip_code: int
    coprocessor: str | None
    declared_rom_size: int
    sram_size: int
    header_checksum: int
    complement: int
    computed_checksum: int
    checksum_valid: bool
    crc32: int
    header_offset: int
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class DeviceStatus:
    connected: bool
    root: str = ""
    firmware: str = ""
    bootloader: str = ""
    version: str = ""
    error: str = ""


@dataclass(frozen=True)
class CartStatus:
    state: str  # "ok", "blank", "error"
    title: str = ""
    mapper_id: int | None = None
    mapper_label: str = ""
    rom_size: str = ""
    sram_size: str = ""
    checksum: str = ""
    detail: str = ""


def find_retrodump_binary(explicit: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_bin = os.environ.get("RETRODUMP_BIN")
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / "target" / "release" / "retrodump")
    candidates.append(repo_root / "target" / "debug" / "retrodump")
    which_bin = shutil.which("retrodump")
    if which_bin:
        candidates.append(Path(which_bin))
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return repo_root / "target" / "release" / "retrodump"


def snes_rom_checksum(data: bytes) -> int:
    """Compute the SNES internal ROM checksum, mirroring non-power-of-two tails."""
    n = len(data)
    if n == 0:
        return 0
    if n & (n - 1) == 0:
        return sum(data) & 0xFFFF
    base = 1 << (n.bit_length() - 1)
    rem = n - base
    total = sum(data[:base])
    tail = data[base:]
    if rem > 0:
        sub = 1 << (rem.bit_length() - 1) if (rem & (rem - 1)) == 0 else (1 << rem.bit_length())
        # Mirror the remainder up to `base` when `rem` divides `base`, matching SNES rules.
        if rem & (rem - 1) == 0:
            repeats = base // rem
            total += sum(tail) * repeats
        else:
            # Recursive power-of-two mirroring for uneven sizes (e.g. 2.5 MiB = 2 MiB + 512 KiB).
            total += snes_rom_checksum(tail) * (base // sub)
    return total & 0xFFFF


def detect_coprocessor(map_mode: int, chip: int, subtype: int) -> str | None:
    if map_mode == 0x3A or (chip in (0xF5, 0xF9) and subtype == 0x00):
        return "SPC7110"
    if chip in (0x43, 0x45):
        return "S-DD1"
    if chip == 0xF3 or (chip >> 4 == 0xF and subtype == 0x03):
        return "CX4"
    if chip == 0x55:
        return "S-RTC"
    if (chip & 0x0F) < 0x03:
        return None
    hi = chip >> 4
    return {
        0x0: "DSP",
        0x1: "Super FX",
        0x2: "OBC1",
        0x3: "SA-1",
        0x4: "S-DD1",
        0x5: "S-RTC",
        0xE: "Other Expansion",
        0xF: f"Custom Chip (subtype 0x{subtype:02X})",
    }.get(hi, f"Expansion (0x{chip:02X})")


def detect_mapper_from_fields(map_mode: int, chip: int, subtype: int) -> int:
    if map_mode == 0x3A:
        return 5  # SPC7110
    if chip in (0x43, 0x45):
        return 6  # S-DD1
    if chip == 0xF3 or ((chip & 0x0F) >= 3 and (chip >> 4) == 0xF and subtype == 0x03):
        return 7  # CX4
    if (map_mode & 0xEF) == 0x25:
        return 3  # ExHiROM
    if (map_mode & 0xEF) == 0x21:
        return 2  # HiROM
    return 1  # LoROM


def _decode_title(raw21: bytes) -> tuple[str, int]:
    nul = raw21.find(0)
    trimmed = raw21 if nul == -1 else raw21[:nul]
    printable = sum(1 for b in trimmed if 0x20 <= b <= 0x7E or 0xA1 <= b <= 0xDF)
    text = "".join(chr(b) if 0x20 <= b <= 0x7E else " " for b in trimmed).strip()
    return text, printable


def _score_candidate(data: bytes, offset: int, expected_kind: str, computed_sum: int) -> tuple[int, dict]:
    if len(data) < offset + 0x40:
        return -999, {}
    hdr = data[offset : offset + 0x40]
    ext = data[offset - 0x10 : offset] if offset >= 0x10 else b"\x00" * 16
    title, printable = _decode_title(hdr[0x00:0x15])
    map_mode = hdr[0x15]
    chip = hdr[0x16]
    size_code = hdr[0x17]
    sram_code = hdr[0x18]
    license_code = hdr[0x1A]
    comp = int.from_bytes(hdr[0x1C:0x1E], "little")
    cksum = int.from_bytes(hdr[0x1E:0x20], "little")
    reset_vec = int.from_bytes(hdr[0x3C:0x3E], "little")
    subtype = ext[0x0F] if license_code == 0x33 and len(ext) == 16 else 0

    score = 0
    if (comp ^ cksum) == 0xFFFF and comp not in (0x0000, 0xFFFF):
        score += 6
    elif (comp ^ cksum) == 0xFFFF:
        score += 2
    if cksum == computed_sum:
        score += 8
    if (map_mode & 0xE0) == 0x20:
        score += 3
    low = map_mode & 0x0F
    if expected_kind == "lorom" and low in (0x00, 0x03):
        score += 5
    elif expected_kind == "hirom" and low in (0x01, 0x0A, 0x02):
        score += 5
    elif expected_kind == "exhirom" and low == 0x05:
        score += 6
    if 0x05 <= size_code <= 0x0E:
        score += 2
    if sram_code <= 0x0A:
        score += 1
    if reset_vec >= 0x8000:
        score += 2
    if printable >= 15:
        score += 3
    elif printable >= 8:
        score += 1

    info = {
        "title": title or "(untitled)",
        "map_mode": map_mode,
        "chip": chip,
        "size_code": size_code,
        "sram_code": sram_code,
        "comp": comp,
        "cksum": cksum,
        "subtype": subtype,
        "offset": offset,
    }
    return score, info


def analyze_rom_bytes(raw: bytes, path: Path | str = "memory.sfc") -> RomAnalysis:
    p = Path(path)
    raw_size = len(raw)
    has_copier = raw_size >= 1536 and (raw_size % 1024) == 512
    clean = raw[512:] if has_copier else raw
    clean_size = len(clean)
    computed = snes_rom_checksum(clean)
    crc = zlib.crc32(clean) & 0xFFFFFFFF

    candidates = [
        ("lorom", 0x007FC0),
        ("hirom", 0x00FFC0),
        ("exhirom", 0x40FFC0),
    ]
    best_score = -1000
    best_info: dict = {}
    best_kind = "lorom"
    for kind, off in candidates:
        sc, info = _score_candidate(clean, off, kind, computed)
        if sc > best_score:
            best_score = sc
            best_info = info
            best_kind = kind

    if not best_info:
        return RomAnalysis(
            path=p,
            raw_size=raw_size,
            clean_size=clean_size,
            has_copier_header=has_copier,
            title=p.stem,
            mapper_id=1,
            mapper_name="LoROM",
            fast_rom=False,
            map_mode=0,
            chip_code=0,
            coprocessor=None,
            declared_rom_size=clean_size,
            sram_size=0,
            header_checksum=0,
            complement=0,
            computed_checksum=computed,
            checksum_valid=False,
            crc32=crc,
            header_offset=0,
            warnings=("File is too small to contain a valid SNES header.",),
        )

    map_mode = best_info["map_mode"]
    chip = best_info["chip"]
    subtype = best_info["subtype"]
    size_code = best_info["size_code"]
    sram_code = best_info["sram_code"]
    comp = best_info["comp"]
    cksum = best_info["cksum"]

    mapper_id = detect_mapper_from_fields(map_mode, chip, subtype)
    # If the header scored cleanly at 0xFFC0/0x40FFC0 despite an unusual map_mode nibble, respect the slot.
    if mapper_id == 1 and best_kind == "hirom":
        mapper_id = 2
    elif mapper_id in (1, 2) and best_kind == "exhirom":
        mapper_id = 3

    declared_rom = (1024 << size_code) if 0x05 <= size_code <= 0x0E else 0
    sram_size = (1024 << sram_code) if 0x01 <= sram_code <= 0x0A else 0
    coproc = detect_coprocessor(map_mode, chip, subtype)
    checksum_ok = ((comp ^ cksum) == 0xFFFF) and (cksum == computed)

    warnings: list[str] = []
    if has_copier:
        warnings.append(
            "512-byte copier header (.smc) detected — will be stripped automatically before flashing."
        )
    if coproc:
        warnings.append(
            f"ROM specifies expansion chip '{coproc}' (type 0x{chip:02X}); plain LoROM/HiROM flash boards lack coprocessors."
        )
    if clean_size > 4 * 1024 * 1024:
        warnings.append(
            f"ROM size ({clean_size / (1024 * 1024):.2f} MiB) exceeds 4 MiB (32 Mbit) C2C2 board capacity."
        )
    if not checksum_ok:
        warnings.append(
            f"Internal checksum mismatch (header 0x{cksum:04X}, complement 0x{comp:04X}, computed 0x{computed:04X}) — common on translation/ROM hacks."
        )

    return RomAnalysis(
        path=p,
        raw_size=raw_size,
        clean_size=clean_size,
        has_copier_header=has_copier,
        title=best_info["title"],
        mapper_id=mapper_id,
        mapper_name=MAPPER_NAMES.get(mapper_id, f"MMC {mapper_id}"),
        fast_rom=bool(map_mode & 0x10),
        map_mode=map_mode,
        chip_code=chip,
        coprocessor=coproc,
        declared_rom_size=declared_rom,
        sram_size=sram_size,
        header_checksum=cksum,
        complement=comp,
        computed_checksum=computed,
        checksum_valid=checksum_ok,
        crc32=crc,
        header_offset=best_info["offset"],
        warnings=tuple(warnings),
    )


def analyze_rom_file(path: Path | str) -> RomAnalysis:
    p = Path(path)
    return analyze_rom_bytes(p.read_bytes(), p)


def parse_device_output(rc: int, output: str) -> DeviceStatus:
    if rc != 0:
        return DeviceStatus(connected=False, error=output.strip() or "No Retro Dumper found.")
    kv: dict[str, str] = {}
    for line in output.splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            kv[k.strip().lower()] = v.strip()
    return DeviceStatus(
        connected=True,
        root=kv.get("root", ""),
        firmware=kv.get("name", ""),
        bootloader=kv.get("second", ""),
        version=kv.get("version", ""),
    )


def parse_cart_info_output(rc: int, output: str) -> CartStatus:
    text = output.strip()
    if rc != 0:
        if "all 0xFF" in text or "no cartridge detected" in text:
            return CartStatus(
                state="blank",
                title="Blank / Erased Flash Board (all 0xFF)",
                detail="Ready to flash — ensure the seated PCB matches your ROM (LoROM vs HiROM).",
            )
        return CartStatus(state="error", detail=text or "Failed to read cartridge info.")
    kv: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().lower()] = v.strip()
    mapper_raw = kv.get("mapper", "")
    mapper_id: int | None = None
    m = re.match(r"^(\d+)", mapper_raw)
    if m:
        mapper_id = int(m.group(1))
    return CartStatus(
        state="ok",
        title=kv.get("title", ""),
        mapper_id=mapper_id,
        mapper_label=mapper_raw,
        rom_size=kv.get("rom size", ""),
        sram_size=kv.get("sram size", ""),
        checksum=kv.get("checksum", ""),
    )


def build_flash_command(
    binary: Path,
    rom_path: Path,
    mapper_id: int,
    *,
    bytewise: bool = True,
    strip_header: bool = True,
    verify: bool = True,
) -> list[str]:
    cmd = [str(binary), "snes", "flash", "--progress", "--mmc", str(mapper_id)]
    if bytewise:
        cmd.append("--bytewise")
    if strip_header:
        cmd.append("--strip-header")
    if not verify:
        cmd.append("--no-verify")
    cmd.append(str(rom_path))
    return cmd


def format_duration(seconds: float) -> str:
    if seconds < 0 or seconds != seconds:
        return "--:--"
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


def format_bytes(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.2f} MiB ({n * 8 // (1024 * 1024)} Mbit)"
    if n >= 1024:
        return f"{n // 1024} KiB"
    return f"{n} B"


def run_gui(binary_path: Path, initial_rom: Path | None = None) -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    class FlasherApp:
        def __init__(self, root: tk.Tk) -> None:
            self.root = root
            self.root.title("SNES LoROM / HiROM Flasher — SFC Damper (retrodump)")
            self.root.geometry("880x720")
            self.root.minsize(780, 620)

            self.binary = binary_path
            self.rom_analysis: RomAnalysis | None = None
            self.cart_status: CartStatus | None = None
            self.device_status: DeviceStatus | None = None
            self.proc: subprocess.Popen[str] | None = None
            self.busy = False
            self.events: queue.Queue[tuple] = queue.Queue()

            self.phase_start = 0.0
            self.current_phase = ""

            self.device_var = tk.StringVar(value="Checking device...")
            self.cart_var = tk.StringVar(value="Checking cartridge...")
            self.rom_path_var = tk.StringVar(value="")
            self.rom_summary_var = tk.StringVar(value="Select a .sfc or .smc ROM file to inspect.")
            self.warning_var = tk.StringVar(value="")
            self.mmc_var = tk.StringVar(value=MAPPERS[0][1])
            self.bytewise_var = tk.BooleanVar(value=True)
            self.strip_var = tk.BooleanVar(value=True)
            self.verify_var = tk.BooleanVar(value=True)
            self.status_var = tk.StringVar(value="Idle")
            self.eta_var = tk.StringVar(value="")
            self.progress_var = tk.DoubleVar(value=0.0)

            self._build_ui()
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
            self.root.after(80, self._poll_events)
            self.refresh_device_and_cart()
            if initial_rom and initial_rom.is_file():
                self.load_rom(initial_rom)

        def _build_ui(self) -> None:
            pad = {"padx": 10, "pady": 6}
            main = ttk.Frame(self.root, padding=10)
            main.pack(fill=tk.BOTH, expand=True)

            # 1. Hardware & Seated Cartridge
            hw_frame = ttk.LabelFrame(main, text="1. Dumper & Seated Cartridge", padding=10)
            hw_frame.pack(fill=tk.X, **pad)
            hw_top = ttk.Frame(hw_frame)
            hw_top.pack(fill=tk.X)
            ttk.Label(hw_top, text="Device:", width=11).pack(side=tk.LEFT)
            ttk.Label(hw_top, textvariable=self.device_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
            self.refresh_btn = ttk.Button(hw_top, text="Refresh Hardware", command=self.refresh_device_and_cart)
            self.refresh_btn.pack(side=tk.RIGHT)

            hw_bot = ttk.Frame(hw_frame)
            hw_bot.pack(fill=tk.X, pady=(6, 0))
            ttk.Label(hw_bot, text="Cartridge:", width=11).pack(side=tk.LEFT, anchor=tk.N)
            ttk.Label(hw_bot, textvariable=self.cart_var, wraplength=680, justify=tk.LEFT).pack(
                side=tk.LEFT, fill=tk.X, expand=True
            )

            # 2. ROM File & Flash Configuration
            rom_frame = ttk.LabelFrame(main, text="2. ROM Image & Board Mapping", padding=10)
            rom_frame.pack(fill=tk.X, **pad)

            file_row = ttk.Frame(rom_frame)
            file_row.pack(fill=tk.X)
            ttk.Label(file_row, text="ROM File:", width=11).pack(side=tk.LEFT)
            self.rom_entry = ttk.Entry(file_row, textvariable=self.rom_path_var)
            self.rom_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
            self.browse_btn = ttk.Button(file_row, text="Browse ROM...", command=self.browse_rom)
            self.browse_btn.pack(side=tk.RIGHT)

            ttk.Label(
                rom_frame,
                textvariable=self.rom_summary_var,
                justify=tk.LEFT,
                wraplength=800,
            ).pack(fill=tk.X, pady=(8, 4))

            self.warning_label = tk.Label(
                rom_frame,
                textvariable=self.warning_var,
                fg="#9c3b00",
                justify=tk.LEFT,
                anchor="w",
                wraplength=800,
            )
            self.warning_label.pack(fill=tk.X)

            opts_row = ttk.Frame(rom_frame)
            opts_row.pack(fill=tk.X, pady=(8, 0))
            ttk.Label(opts_row, text="Board MMC:", width=11).pack(side=tk.LEFT)
            self.mmc_combo = ttk.Combobox(
                opts_row,
                textvariable=self.mmc_var,
                values=[label for _, label in MAPPERS],
                state="readonly",
                width=33,
            )
            self.mmc_combo.pack(side=tk.LEFT, padx=(0, 14))
            self.mmc_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_warnings())

            ttk.Checkbutton(
                opts_row,
                text="C2C2 Bytewise Mode (3rd-party boards)",
                variable=self.bytewise_var,
            ).pack(side=tk.LEFT, padx=(0, 12))
            ttk.Checkbutton(
                opts_row,
                text="Strip 512B .smc header",
                variable=self.strip_var,
            ).pack(side=tk.LEFT, padx=(0, 12))
            ttk.Checkbutton(
                opts_row,
                text="Verify read-back",
                variable=self.verify_var,
            ).pack(side=tk.LEFT)

            # 3. Actions
            act_frame = ttk.LabelFrame(main, text="3. Cartridge Operations", padding=10)
            act_frame.pack(fill=tk.X, **pad)
            self.flash_btn = ttk.Button(act_frame, text="Flash ROM to Cartridge", command=self.start_flash)
            self.flash_btn.pack(side=tk.LEFT, padx=(0, 8))
            self.dump_btn = ttk.Button(act_frame, text="Dump ROM...", command=self.start_dump)
            self.dump_btn.pack(side=tk.LEFT, padx=(0, 8))
            self.read_save_btn = ttk.Button(act_frame, text="Backup Save (.srm)...", command=self.start_read_save)
            self.read_save_btn.pack(side=tk.LEFT, padx=(0, 8))
            self.write_save_btn = ttk.Button(act_frame, text="Write Save (.srm)...", command=self.start_write_save)
            self.write_save_btn.pack(side=tk.LEFT, padx=(0, 8))
            self.cancel_btn = ttk.Button(act_frame, text="Cancel", command=self.cancel_task, state=tk.DISABLED)
            self.cancel_btn.pack(side=tk.RIGHT)

            # 4. Progress & Log
            prog_frame = ttk.LabelFrame(main, text="4. Progress & Output Log", padding=10)
            prog_frame.pack(fill=tk.BOTH, expand=True, **pad)

            stat_row = ttk.Frame(prog_frame)
            stat_row.pack(fill=tk.X)
            ttk.Label(stat_row, textvariable=self.status_var).pack(side=tk.LEFT)
            ttk.Label(stat_row, textvariable=self.eta_var).pack(side=tk.RIGHT)

            self.pbar = ttk.Progressbar(
                prog_frame,
                variable=self.progress_var,
                maximum=100.0,
                mode="determinate",
            )
            self.pbar.pack(fill=tk.X, pady=(6, 8))

            log_wrap = ttk.Frame(prog_frame)
            log_wrap.pack(fill=tk.BOTH, expand=True)
            self.log_text = tk.Text(
                log_wrap,
                height=14,
                wrap=tk.WORD,
                state=tk.DISABLED,
                font=("Monospace", 9),
            )
            scroll = ttk.Scrollbar(log_wrap, orient=tk.VERTICAL, command=self.log_text.yview)
            self.log_text.configure(yscrollcommand=scroll.set)
            self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.RIGHT, fill=tk.Y)

        def selected_mapper_id(self) -> int:
            val = self.mmc_var.get()
            for mid, label in MAPPERS:
                if label == val:
                    return mid
            return 1

        def set_mapper_id(self, mapper_id: int) -> None:
            for mid, label in MAPPERS:
                if mid == mapper_id:
                    self.mmc_var.set(label)
                    return

        def log(self, msg: str) -> None:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, msg.rstrip("\r\n") + "\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        def _set_busy(self, busy: bool) -> None:
            self.busy = busy
            state = tk.DISABLED if busy else tk.NORMAL
            for btn in (
                self.refresh_btn,
                self.browse_btn,
                self.flash_btn,
                self.dump_btn,
                self.read_save_btn,
                self.write_save_btn,
            ):
                btn.configure(state=state)
            self.mmc_combo.configure(state=tk.DISABLED if busy else "readonly")
            self.cancel_btn.configure(state=tk.NORMAL if busy else tk.DISABLED)
            if not busy:
                self.pbar.stop()
                self.pbar.configure(mode="determinate")

        def browse_rom(self) -> None:
            initial_dir = Path.home() / "Downloads"
            if self.rom_path_var.get():
                parent = Path(self.rom_path_var.get()).parent
                if parent.is_dir():
                    initial_dir = parent
            chosen = filedialog.askopenfilename(
                parent=self.root,
                title="Select SNES ROM (.sfc / .smc)",
                initialdir=str(initial_dir),
                filetypes=[("SNES ROMs", "*.sfc *.smc *.SFC *.SMC"), ("All files", "*.*")],
            )
            if chosen:
                self.load_rom(Path(chosen))

        def load_rom(self, path: Path) -> None:
            try:
                info = analyze_rom_file(path)
            except OSError as exc:
                messagebox.showerror("Error Reading ROM", str(exc), parent=self.root)
                return
            self.rom_analysis = info
            self.rom_path_var.set(str(path))
            self.set_mapper_id(info.mapper_id)
            self.strip_var.set(info.has_copier_header or True)

            speed = "FastROM" if info.fast_rom else "SlowROM"
            ck_txt = (
                f"OK (0x{info.header_checksum:04X})"
                if info.checksum_valid
                else f"0x{info.header_checksum:04X} (computed 0x{info.computed_checksum:04X})"
            )
            copier_txt = "Yes (512 bytes)" if info.has_copier_header else "No (clean .sfc)"
            self.rom_summary_var.set(
                f"Title: {info.title}   |   Detected: {info.mapper_name} ({speed}, mode 0x{info.map_mode:02X})   |   "
                f"Size: {format_bytes(info.clean_size)}   |   SRAM: {format_bytes(info.sram_size)}\n"
                f"Copier Header: {copier_txt}   |   Checksum: {ck_txt}   |   CRC32: 0x{info.crc32:08X}"
            )
            self._update_warnings()
            self.log(
                f"Loaded ROM: {path.name} -> {info.mapper_name}, {info.clean_size} bytes, CRC32 0x{info.crc32:08X}"
            )

        def _update_warnings(self) -> None:
            notes: list[str] = []
            if self.rom_analysis:
                notes.extend(self.rom_analysis.warnings)
                chosen_mmc = self.selected_mapper_id()
                if chosen_mmc != self.rom_analysis.mapper_id:
                    notes.append(
                        f"Selected MMC ({MAPPER_NAMES.get(chosen_mmc)}) overrides ROM header ({self.rom_analysis.mapper_name})."
                    )
                if (
                    self.cart_status
                    and self.cart_status.state == "ok"
                    and self.cart_status.mapper_id in (1, 2)
                    and chosen_mmc in (1, 2)
                    and self.cart_status.mapper_id != chosen_mmc
                ):
                    notes.append(
                        f"Heads-up: seated cartridge currently holds a {MAPPER_NAMES[self.cart_status.mapper_id]} ROM, "
                        f"while target is {MAPPER_NAMES[chosen_mmc]}. Verify the physical LoROM/HiROM PCB matches!"
                    )
            self.warning_var.set("\n".join(f"• {w}" for w in notes))

        def refresh_device_and_cart(self) -> None:
            if self.busy:
                return
            if not self.binary.is_file():
                self.device_var.set(f"retrodump binary not found at {self.binary}")
                self.cart_var.set("Build with `cargo build --release` first.")
                return
            self.device_var.set("Refreshing...")
            self.cart_var.set("Reading header...")

            def worker() -> None:
                dev_res = subprocess.run(
                    [str(self.binary), "device"],
                    capture_output=True,
                    text=True,
                )
                dev = parse_device_output(dev_res.returncode, dev_res.stdout + dev_res.stderr)
                if not dev.connected:
                    self.events.put(("hw", dev, CartStatus(state="error", detail="Connect the dumper via USB.")))
                    return
                info_res = subprocess.run(
                    [str(self.binary), "snes", "info"],
                    capture_output=True,
                    text=True,
                )
                cart = parse_cart_info_output(info_res.returncode, info_res.stdout + info_res.stderr)
                self.events.put(("hw", dev, cart))

            threading.Thread(target=worker, daemon=True).start()

        def start_flash(self) -> None:
            if self.busy:
                return
            path_str = self.rom_path_var.get().strip()
            if not path_str:
                messagebox.showwarning("No ROM Selected", "Select a .sfc or .smc ROM file first.", parent=self.root)
                return
            rom_path = Path(path_str)
            if not rom_path.is_file():
                messagebox.showerror("File Not Found", f"ROM file does not exist:\n{rom_path}", parent=self.root)
                return
            if self.rom_analysis is None or self.rom_analysis.path != rom_path:
                self.load_rom(rom_path)
                if self.rom_analysis is None:
                    return

            mmc = self.selected_mapper_id()
            mmc_label = MAPPER_NAMES.get(mmc, f"MMC {mmc}")
            bytewise = self.bytewise_var.get()
            strip = self.strip_var.get()
            verify = self.verify_var.get()
            size_bytes = self.rom_analysis.clean_size if strip else self.rom_analysis.raw_size
            est = (
                f"~{max(1, round(size_bytes / 580 / 60))} min (bytewise unlock-bypass)"
                if bytewise
                else "< 2 min (firmware bulk mode)"
            )
            extra_warn = ""
            if self.warning_var.get():
                extra_warn = f"\n\nNotes:\n{self.warning_var.get()}"

            ok = messagebox.askyesno(
                "Confirm Cartridge Erase & Flash",
                f"Erase the seated flash cartridge and write:\n\n"
                f"  ROM: {rom_path.name}\n"
                f"  Title: {self.rom_analysis.title}\n"
                f"  Mapper: {mmc_label} (--mmc {mmc})\n"
                f"  Write Size: {format_bytes(size_bytes)}\n"
                f"  Mode: {est}\n"
                f"  Verify Read-Back: {'Yes' if verify else 'No'}"
                f"{extra_warn}\n\nProceed?",
                parent=self.root,
            )
            if not ok:
                return

            cmd = build_flash_command(
                self.binary,
                rom_path,
                mmc,
                bytewise=bytewise,
                strip_header=strip,
                verify=verify,
            )
            self._run_streaming_command("Flash", cmd, refresh_after=True)

        def start_dump(self) -> None:
            if self.busy:
                return
            default_name = "dump.sfc"
            if self.cart_status and self.cart_status.state == "ok" and self.cart_status.title:
                safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", self.cart_status.title).strip()
                if safe:
                    default_name = f"{safe}.sfc"
            out = filedialog.asksaveasfilename(
                parent=self.root,
                title="Save Dumped ROM As",
                initialfile=default_name,
                defaultextension=".sfc",
                filetypes=[("SNES ROM", "*.sfc"), ("All files", "*.*")],
            )
            if not out:
                return
            cmd = [str(self.binary), "snes", "dump", "--progress", "-o", out]
            if self.cart_status and self.cart_status.state != "ok":
                cmd.extend(["--mmc", str(self.selected_mapper_id())])
            if not self.verify_var.get():
                cmd.append("--no-verify")
            self._run_streaming_command("Dump", cmd, refresh_after=False)

        def start_read_save(self) -> None:
            if self.busy:
                return
            default_name = "save.srm"
            if self.cart_status and self.cart_status.state == "ok" and self.cart_status.title:
                safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", self.cart_status.title).strip()
                if safe:
                    default_name = f"{safe}.srm"
            out = filedialog.asksaveasfilename(
                parent=self.root,
                title="Backup Cartridge SRAM Save As",
                initialfile=default_name,
                defaultextension=".srm",
                filetypes=[("SNES SRAM Save", "*.srm"), ("All files", "*.*")],
            )
            if not out:
                return
            cmd = [str(self.binary), "snes", "read-save", "-o", out]
            self._run_streaming_command("Backup Save", cmd, refresh_after=False)

        def start_write_save(self) -> None:
            if self.busy:
                return
            chosen = filedialog.askopenfilename(
                parent=self.root,
                title="Select SRAM Save (.srm) to Write to Cartridge",
                filetypes=[("SNES SRAM Save", "*.srm *.sav"), ("All files", "*.*")],
            )
            if not chosen:
                return
            if not messagebox.askyesno(
                "Confirm SRAM Overwrite",
                f"Overwrite cartridge SRAM with:\n{chosen}\n\nProceed?",
                parent=self.root,
            ):
                return
            cmd = [str(self.binary), "snes", "write-save", chosen]
            self._run_streaming_command("Write Save", cmd, refresh_after=False)

        def _run_streaming_command(self, label: str, cmd: list[str], *, refresh_after: bool) -> None:
            self._set_busy(True)
            self.progress_var.set(0.0)
            self.current_phase = ""
            self.phase_start = time.monotonic()
            self.status_var.set(f"{label}: starting...")
            self.eta_var.set("")
            self.log(f"$ {' '.join(cmd)}")

            def worker() -> None:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                    )
                    self.proc = proc
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if not line:
                            continue
                        m = PROGRESS_RE.match(line)
                        if m:
                            self.events.put(
                                ("progress", label, m.group(1), int(m.group(2)), int(m.group(3)))
                            )
                        else:
                            self.events.put(("log", line))
                    rc = proc.wait()
                    self.proc = None
                    self.events.put(("done", label, rc, refresh_after))
                except OSError as exc:
                    self.proc = None
                    self.events.put(("log", f"Error launching retrodump: {exc}"))
                    self.events.put(("done", label, 1, False))

            threading.Thread(target=worker, daemon=True).start()

        def cancel_task(self) -> None:
            if not self.busy or self.proc is None:
                return
            if not messagebox.askyesno(
                "Cancel Running Operation?",
                "Interrupting an active flash after erase leaves the cartridge partially programmed "
                "(you can re-flash it afterward).\n\nStop now?",
                parent=self.root,
            ):
                return
            try:
                self.proc.terminate()
                self.log("Cancellation requested by user.")
            except OSError:
                pass

        def _poll_events(self) -> None:
            while True:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                kind = ev[0]
                if kind == "hw":
                    _, dev, cart = ev
                    self.device_status = dev
                    self.cart_status = cart
                    if dev.connected:
                        self.device_var.set(
                            f"{dev.firmware} (build {dev.version}, bootloader {dev.bootloader}) at {dev.root}"
                        )
                    else:
                        self.device_var.set(f"Disconnected — {dev.error}")
                    if cart.state == "ok":
                        self.cart_var.set(
                            f"{cart.title}  |  Mapper: {cart.mapper_label}  |  "
                            f"ROM: {cart.rom_size}  |  SRAM: {cart.sram_size}  |  Checksum: {cart.checksum}"
                        )
                    elif cart.state == "blank":
                        self.cart_var.set(f"{cart.title} — {cart.detail}")
                    else:
                        self.cart_var.set(cart.detail)
                    self._update_warnings()
                elif kind == "log":
                    self.log(ev[1])
                elif kind == "progress":
                    _, label, phase, done, total = ev
                    now = time.monotonic()
                    if phase != self.current_phase:
                        self.current_phase = phase
                        self.phase_start = now
                    if phase == "erase":
                        self.pbar.configure(mode="indeterminate")
                        self.pbar.start(12)
                        self.status_var.set(f"{label}: erasing flash chip...")
                        self.eta_var.set("")
                    else:
                        if str(self.pbar.cget("mode")) != "determinate":
                            self.pbar.stop()
                            self.pbar.configure(mode="determinate")
                        pct = (done * 100.0 / total) if total > 0 else 0.0
                        self.progress_var.set(pct)
                        elapsed = max(0.001, now - self.phase_start)
                        rate = done / elapsed
                        rem = ((total - done) / rate) if rate > 1.0 and total >= done else 0.0
                        self.status_var.set(
                            f"{label} ({phase}): {done:,} / {total:,} B ({pct:.1f}%)"
                        )
                        self.eta_var.set(
                            f"{rate:,.0f} B/s  |  Elapsed {format_duration(elapsed)}  |  ETA {format_duration(rem)}"
                        )
                elif kind == "done":
                    _, label, rc, refresh_after = ev
                    self._set_busy(False)
                    if rc == 0:
                        self.progress_var.set(100.0)
                        self.status_var.set(f"{label}: completed successfully.")
                        self.log(f"[{label} OK]")
                        if refresh_after:
                            self.refresh_device_and_cart()
                    else:
                        self.status_var.set(f"{label}: failed (exit code {rc}).")
                        self.log(f"[{label} FAILED with exit code {rc}]")
                        messagebox.showerror(
                            f"{label} Failed",
                            f"{label} exited with code {rc}.\nCheck the output log for details.",
                            parent=self.root,
                        )
            self.root.after(80, self._poll_events)

        def _on_close(self) -> None:
            if self.busy and self.proc is not None:
                if not messagebox.askyesno(
                    "Operation Still Running",
                    "An operation is currently running. Terminate it and close?",
                    parent=self.root,
                ):
                    return
                try:
                    self.proc.terminate()
                except OSError:
                    pass
            self.root.destroy()

    root = tk.Tk()
    FlasherApp(root)
    root.mainloop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tkinter GUI for SNES LoROM/HiROM cartridge flashing via retrodump")
    parser.add_argument("rom", nargs="?", help="Optional .sfc/.smc ROM file to pre-load")
    parser.add_argument("--bin", dest="binary", help="Path to retrodump executable")
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Analyze the given ROM file in terminal without opening a GUI window",
    )
    args = parser.parse_args(argv)

    binary = find_retrodump_binary(args.binary)
    rom_path = Path(args.rom).expanduser() if args.rom else None

    if args.inspect:
        if rom_path is None:
            parser.error("--inspect requires a ROM file path")
        info = analyze_rom_file(rom_path)
        print(f"File:          {info.path}")
        print(f"Raw size:      {info.raw_size} bytes")
        print(f"Clean size:    {info.clean_size} bytes")
        print(f"Copier header: {info.has_copier_header}")
        print(f"Title:         {info.title}")
        print(f"Mapper:        {info.mapper_id} ({info.mapper_name})")
        print(f"Map mode:      0x{info.map_mode:02X} ({'FastROM' if info.fast_rom else 'SlowROM'})")
        print(f"Chip code:     0x{info.chip_code:02X} ({info.coprocessor or 'ROM/SRAM only'})")
        print(f"SRAM size:     {info.sram_size} bytes")
        print(
            f"Checksum:      0x{info.header_checksum:04X} (computed 0x{info.computed_checksum:04X}, valid={info.checksum_valid})"
        )
        print(f"CRC32:         0x{info.crc32:08X}")
        for w in info.warnings:
            print(f"Warning:       {w}")
        return 0

    run_gui(binary, rom_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
