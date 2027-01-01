#!/usr/bin/env python3
"""Unit tests for the SNES Flasher Tkinter GUI's ROM analyzer and CLI integration."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snes_flasher as sf  # noqa: E402


def make_synthetic_rom(
    size: int,
    header_off: int,
    *,
    title: bytes = b"SYNTHETIC TEST       ",
    map_mode: int = 0x20,
    chip: int = 0x00,
    size_code: int = 0x09,
    sram_code: int = 0x00,
    subtype: int = 0x00,
    copier_header: bool = False,
) -> bytes:
    buf = bytearray([0xEA] * size)
    if subtype:
        buf[header_off - 0x01] = subtype
        buf[header_off + 0x1A] = 0x33
    buf[header_off : header_off + 21] = title[:21].ljust(21, b" ")
    buf[header_off + 0x15] = map_mode
    buf[header_off + 0x16] = chip
    buf[header_off + 0x17] = size_code
    buf[header_off + 0x18] = sram_code
    # Seed complement=0xFFFF, checksum=0x0000 so their byte sum is 0xFE + 0x01 = 0x1FE?
    # Wait: 0xFF + 0xFF + 0x00 + 0x00 = 0x1FE, whereas any (comp ^ cksum == 0xFFFF) pair
    # has (comp_lo + comp_hi + ck_lo + ck_hi) == (0xFF + 0xFF) == 0x1FE!
    buf[header_off + 0x1C : header_off + 0x1E] = (0xFFFF).to_bytes(2, "little")
    buf[header_off + 0x1E : header_off + 0x20] = (0x0000).to_bytes(2, "little")
    buf[header_off + 0x3C : header_off + 0x3E] = (0x8000).to_bytes(2, "little")
    cksum = sf.snes_rom_checksum(bytes(buf))
    comp = cksum ^ 0xFFFF
    buf[header_off + 0x1C : header_off + 0x1E] = comp.to_bytes(2, "little")
    buf[header_off + 0x1E : header_off + 0x20] = cksum.to_bytes(2, "little")
    if copier_header:
        return b"\x00" * 512 + bytes(buf)
    return bytes(buf)


class SnesFlasherTests(unittest.TestCase):
    def test_lorom_and_smc_copier_header_detection(self) -> None:
        raw = make_synthetic_rom(
            512 * 1024,
            0x7FC0,
            title=b"LOROM GAME",
            map_mode=0x20,
            chip=0x02,
            size_code=0x09,
            sram_code=0x03,
            copier_header=True,
        )
        info = sf.analyze_rom_bytes(raw, "lorom_game.smc")
        self.assertTrue(info.has_copier_header)
        self.assertEqual(info.raw_size, 512 * 1024 + 512)
        self.assertEqual(info.clean_size, 512 * 1024)
        self.assertEqual(info.mapper_id, 1)
        self.assertEqual(info.mapper_name, "LoROM")
        self.assertEqual(info.title, "LOROM GAME")
        self.assertEqual(info.sram_size, 8192)
        self.assertTrue(info.checksum_valid)
        self.assertTrue(any("512-byte copier header" in w for w in info.warnings))

    def test_hirom_fastrom_detection(self) -> None:
        raw = make_synthetic_rom(
            1024 * 1024,
            0xFFC0,
            title=b"HIROM FAST",
            map_mode=0x31,
            chip=0x02,
            size_code=0x0A,
            sram_code=0x03,
        )
        info = sf.analyze_rom_bytes(raw, "hirom.sfc")
        self.assertFalse(info.has_copier_header)
        self.assertEqual(info.mapper_id, 2)
        self.assertEqual(info.mapper_name, "HiROM")
        self.assertTrue(info.fast_rom)
        self.assertTrue(info.checksum_valid)

    def test_exhirom_and_over_4mb_warning(self) -> None:
        raw = make_synthetic_rom(
            6 * 1024 * 1024,
            0x40FFC0,
            title=b"TALES EXHIROM",
            map_mode=0x35,
            chip=0x02,
            size_code=0x0D,
            sram_code=0x03,
        )
        info = sf.analyze_rom_bytes(raw, "exhirom.sfc")
        self.assertEqual(info.mapper_id, 3)
        self.assertEqual(info.mapper_name, "ExHiROM")
        self.assertTrue(info.checksum_valid)
        self.assertTrue(any("exceeds 4 MiB" in w for w in info.warnings))

    def test_coprocessor_warnings_and_special_mappers(self) -> None:
        sa1 = make_synthetic_rom(1024 * 1024, 0x7FC0, title=b"SA1 TEST", map_mode=0x23, chip=0x35)
        info_sa1 = sf.analyze_rom_bytes(sa1, "sa1.sfc")
        self.assertEqual(info_sa1.coprocessor, "SA-1")
        self.assertTrue(any("SA-1" in w for w in info_sa1.warnings))

        cx4 = make_synthetic_rom(
            1024 * 1024, 0x7FC0, title=b"MEGAMAN X2", map_mode=0x20, chip=0xF3, subtype=0x03
        )
        info_cx4 = sf.analyze_rom_bytes(cx4, "mmx2.sfc")
        self.assertEqual(info_cx4.mapper_id, 7)
        self.assertEqual(info_cx4.coprocessor, "CX4")

    def test_parse_device_and_cart_outputs(self) -> None:
        dev = sf.parse_device_output(
            0,
            "root:     /run/media/chocoelho/GEN\n"
            "name:     GEN_PCB02_FW400\n"
            "second:   BOOT_GEN_V2_V003\n"
            "version:  20260520\n",
        )
        self.assertTrue(dev.connected)
        self.assertEqual(dev.firmware, "GEN_PCB02_FW400")
        self.assertEqual(dev.version, "20260520")

        blank = sf.parse_cart_info_output(
            1, "retrodump: snes: no cartridge detected (header block is all 0xFF)\n"
        )
        self.assertEqual(blank.state, "blank")

        ok = sf.parse_cart_info_output(
            0,
            "title:     Metal Warriors (USA)\n"
            "mapper:    1 (LOROM)\n"
            "rom size:  2097152 bytes (16 Mbit)\n"
            "sram size: 0 bytes (0 Kbit)\n"
            "checksum:  0x53F6 (complement 0xAC09, header valid)\n",
        )
        self.assertEqual(ok.state, "ok")
        self.assertEqual(ok.mapper_id, 1)
        self.assertEqual(ok.title, "Metal Warriors (USA)")

    def test_build_flash_command(self) -> None:
        cmd = sf.build_flash_command(
            Path("/bin/retrodump"),
            Path("/roms/game.smc"),
            2,
            bytewise=True,
            strip_header=True,
            verify=True,
        )
        self.assertEqual(
            cmd,
            [
                "/bin/retrodump",
                "snes",
                "flash",
                "--progress",
                "--mmc",
                "2",
                "--bytewise",
                "--strip-header",
                "/roms/game.smc",
            ],
        )


if __name__ == "__main__":
    unittest.main()
