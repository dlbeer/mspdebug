#!/usr/bin/env python3
# MSPDebug - debugging tool for MSP430 MCUs
# Copyright (C) 2026 Marian Buschsieweke
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA  02110-1301  USA
"""Generate chipinfo.db from the source code of TI's MSP Debug Stack.

The source code (MSPDebugStack_OS_Package_*.zip) is available at
https://www.ti.com/tool/MSPDS
"""

import argparse
import io
import re
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, NamedTuple

DLL430 = "DLL430_v3/src/TI/DLL430/"

# Changes to TI's function mapping, as {function: {TI's value: our value}}
FUNCTION_OVERRIDES = {
    # From mspdebug commit 9269d22d2b4f ("chipinfo db: fix entries"), which gives
    # no reason. With eZ-FET firmware 3.12 both work on FR5994 and FR6989, but
    # older firmware may need this.
    "SingleStep": {"SingleStepJStateXv2": "SingleStepXv2"},
}


class Funclet(NamedTuple):
    """A funclet as in chipinfo.db"""

    name: str
    max_payload: int
    # The first word is the entry point
    words: list[int]


# Name in the XML files: (C array in FuncletCode.h, name in chipinfo.db,
#                         max. payload)
# See fromXml(FuncletMapping *, ...) in TI's fromxml.cpp
FUNCLETS = {
    "EraseDCO": ("eraseFuncletCodeDCO", "erase_dco", 4),
    "EraseXDCO": ("eraseFuncletCodeXDCO", "erase_xdco", 4),
    "EraseFLL": ("eraseFuncletCodeFLL", "erase_fll", 4),
    "EraseXFLL": ("eraseFuncletCodeXFLL", "erase_xfll", 4),
    "EraseXv2": ("eraseFuncletCodeXv2", "erase_xv2", 0),
    "EraseXv2FRAM": ("eraseFuncletCodeXv2FRAM", "erase_xv2_fram", 0),
    "EraseFR41xx": ("eraseFuncletCodeXv2FR41xx", "erase_xv2_fr41xx", 0),
    "WriteDCO": ("writeFuncletCodeDCO", "write_dco", 128),
    "WriteXDCO": ("writeFuncletCodeXDCO", "write_xdco", 256),
    "Write430I": ("writeFuncletCode430I", "write_430i", 128),
    "WriteFLL": ("writeFuncletCodeFLL", "write_fll", 128),
    "WriteXFLL": ("writeFuncletCodeXFLL", "write_xfll", 256),
    "WriteXv2": ("writeFuncletCodeXv2", "write_xv2", 0),
    "WriteXv2FRAM": ("writeFuncletCodeXv2FRAM", "write_xv2_fram", 0),
    "WriteXv2Word": ("writeFuncletCodeXv2WordMode", "write_xv2_word", 0),
    # Not used by any device
    "UnlockBslXv2": ("UnlockBslFuncletCodeXv2", "bsl_unlock_xv2", 0),
}

CLOCK_CONTROL = {
    "GCC_NONE": 0,
    "GCC_STANDARD": 1,
    "GCC_EXTENDED": 2,
    "GCC_STANDARD_I": 3,
}

ID_FIELDS = (
    # XML, chipinfo.db, format
    ("version", ".ver_id\t\t", "04x"),
    ("subversion", ".ver_sub_id\t", "04x"),
    ("revision", ".revision\t", "02x"),
    ("maxRevision", ".max_revision\t", "02x"),
    ("fab", ".fab\t\t", "02x"),
    ("self", ".self\t\t", "04x"),
    ("config", ".config\t\t", "02x"),
    ("fuses", ".fuses\t\t", "02x"),
    ("activationKey", ".activation_key\t", "08x"),
)

VOLTAGE_FIELDS = (
    ("vccMin", ".vcc_min\t"),
    ("vccMax", ".vcc_max\t"),
    ("vccFlashMin", ".vcc_flash_min\t"),
    ("vccSecureMin", ".vcc_secure_min\t"),
    ("vppSecureMin", ".vpp_secure_min\t"),
    ("vppSecureMax", ".vpp_secure_max\t"),
)

POWER_FIELDS = (
    ("testRegMask", ".reg_mask\t\t"),
    ("testRegEnableLpm5", ".enable_lpm5\t\t"),
    ("testRegDisableLpm5", ".disable_lpm5\t\t"),
    ("testReg3VMask", ".reg_mask_3v\t\t"),
    ("testReg3VEnableLpm5", ".enable_lpm5_3v\t\t"),
    ("testReg3VDisableLpm5", ".disable_lpm5_3v\t"),
)

FEATURES = (
    # The feature NO_BSL is derived from the memory layout
    ("features", "i2c", "I2C"),
    ("features", "lcfe", "LCFE"),
    ("features", "quickMemRead", "QUICK_MEM_READ"),
    ("features", "stopFllDbg", "SFLLDH"),
    ("features", "hasFram", "FRAM"),
    ("", "", "NO_BSL"),
    ("extFeatures", "tmr", "TMR"),
    ("extFeatures", "jtag", "JTAG"),
    ("extFeatures", "dtc", "DTC"),
    ("extFeatures", "sync", "SYNC"),
    ("extFeatures", "instr", "INSTR"),
    ("extFeatures", "_1377", "1337"),
    ("extFeatures", "psach", "PSACH"),
)

# An element from the XML files: maps the name (or index) of each child
# either to its text or, if it has children, to another element
Element = dict[str, Any]


def num(element: Element, name: str) -> int:
    """Get an integer from an element, 0 if missing"""
    return int(element.get(name, "0"), 0)


# Children that are told apart by an attribute rather than by their name
KEYS = {"eemTimer": "index", "eemClock": "index", "memory": "name"}


class DeviceDb:
    """TI's device database

    An element with the attribute "ref" starts as a copy of the element of the
    same type with that ID, all others start empty.
    """

    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.loaded: set[str] = set()
        self.by_id: dict[tuple[str, str], Element] = {}
        self.devices: list[Element] = []

        for name in archive.namelist():
            if name.endswith(".xml"):
                self.load(name)

        self.devices.sort(key=self.sort_key)
        keys = [self.sort_key(device) for device in self.devices]
        if len(keys) != len(set(keys)):
            sys.exit("error: several devices with the same ID")

    @staticmethod
    def sort_key(device: Element) -> tuple[int, ...]:
        """Devices are matched in this order"""
        code = device["idCode"]
        return tuple(num(code, f[0]) for f in ID_FIELDS if f[0] != "maxRevision")

    def load(self, name: str) -> None:
        """Load an XML file and the files it imports"""
        if name in self.loaded:
            return
        self.loaded.add(name)

        text = self.archive.read(name).decode("utf-8-sig")
        # Some elements have the same ID attribute twice
        text = re.sub(r'( id="[^"]*")\1', r"\1", text)
        root = ET.fromstring(text)

        for imp in root.iterfind("import"):
            self.load("devices/" + imp.attrib["file"])

        for node in root:
            if node.tag == "import":
                continue
            element = self.parse(node)
            if node.tag != "device" or not element.get("description"):
                continue
            # MSP432 is not supported
            if element["description"].startswith("MSP432"):
                continue
            if num(element.get("idCode", {}), "version"):
                self.devices.append(element)

    def parse(self, node: ET.Element) -> Element:
        """Parse an element that has children"""
        element: Element = {}
        if "ref" in node.attrib:
            element = dict(self.by_id[node.tag, node.attrib["ref"]])

        for child in node:
            key = child.attrib[KEYS[child.tag]] if child.tag in KEYS else child.tag
            if len(child) or "ref" in child.attrib or not (child.text or "").strip():
                element[key] = self.parse(child)
            else:
                element[key] = (child.text or "").strip()

        if "id" in node.attrib:
            self.by_id[node.tag, node.attrib["id"]] = element
        return element


def parse_funclets(header: str) -> dict[str, Funclet]:
    """Get the funclets from FuncletCode.h, by their name in the XML files"""
    header = re.sub(r"//[^\n]*|/\*.*?\*/", "", header, flags=re.DOTALL)
    funclets = {}
    for xml_name, (array, name, max_payload) in FUNCLETS.items():
        match = re.search(rf"\b{array}\[\]\s*=\s*{{(.*?)}}", header, re.DOTALL)
        if not match:
            sys.exit(f"error: {array} not found")
        words = [int(w, 0) for w in match[1].replace(",", " ").split()]
        funclets[xml_name] = Funclet(name, max_payload, words)
    return funclets


def parse_functions(header: str) -> dict[str, int]:
    """Get the function IDs from hal.h"""
    macros = header[header.index("#define MACRO_LIST") :]
    macros = macros[: macros.index("enum hal_id")]
    names = re.findall(r"^\s+MACRO\((\w+)\)", macros, re.MULTILINE)
    return {name: i for i, name in enumerate(names, start=1)}


def format_funclet(funclet: Funclet) -> str:
    """Format a funclet as C code"""
    code = [f"0x{w:04x}," for w in funclet.words[1:]]
    lines = "".join(
        f"\t\t{' '.join(code[i : i + 4])}\n" for i in range(0, len(code), 4)
    )
    return (
        f"static const struct chipinfo_funclet {funclet.name} = {{\n"
        f"\t.code_size\t= {len(code)},\n"
        f"\t.max_payload\t= {funclet.max_payload},\n"
        f"\t.entry_point\t= 0x{funclet.words[0]:04x},\n"
        f"\t.code\t\t= {{\n{lines}\t}}\n}};\n\n"
    )


def format_clocks(clocks: Element) -> str:
    """Format the clock info of a device"""
    timers = [clocks.get("eemTimers", {}).get(str(i), {}) for i in range(32)]
    # Bits 0 to 15 are for the timers 15 to 0, bits 16 to 31 for 31 to 16
    mclk = sum(
        1 << (i ^ 15) for i, t in enumerate(timers) if t.get("defaultStop") == "true"
    )
    out = f"\t\t.clock_control\t= 0x{CLOCK_CONTROL[clocks.get('clockControl', 'GCC_NONE')]:02x},\n"
    out += f"\t\t.mclk_control\t= 0x{mclk:08x},\n\t\t.clock_map\t= {{\n"
    for timer in timers:
        if timer:
            out += f'\t\t\t{{"{timer["name"]}", 0x{num(timer, "value"):02x}}},\n'
        else:
            out += "\t\t\t{0},\n"
    return out + "\t\t},\n"


def format_id(name: str, element: Element, with_range: bool) -> str:
    """Format the ID or the ID mask of a device"""
    out = f"\t\t.{name}\t\t= {{\n"
    for xml_name, field, fmt in ID_FIELDS:
        if xml_name != "maxRevision" or with_range:
            out += f"\t\t\t{field}= 0x{num(element, xml_name):{fmt}},\n"
    return out + "\t\t},\n"


def format_functions(mapping: Element, functions: dict[str, int]) -> str:
    """Format the function mapping of a device"""
    out = "\t\t.v3_functions\t= {\n"
    for src, dst in sorted(mapping.items(), key=lambda item: functions[item[0]]):
        ours = FUNCTION_OVERRIDES.get(src, {}).get(dst, dst)
        original = "" if ours == dst else f"/*0x{functions[dst]:02x}*/"
        out += f"\t\t\t[0x{functions[src]:02x}]\t= 0x{functions[ours]:02x}{original},\n"
    return out + "\t\t},\n"


def format_features(device: Element) -> str:
    """Format the clock system and the features of a device"""
    clock_system = device.get("features", {}).get("clockSystem", "BC_1xx").upper()
    clock_system = clock_system.replace("FLLPLUS", "FLL_PLUS")
    out = f"\t\t.clock_sys\t= CHIPINFO_CLOCK_SYS_{clock_system},\n\t\t.features\t= 0"
    for group, xml_name, name in FEATURES:
        if name == "NO_BSL":
            enabled = not any("Bsl" in memory for memory in device["memoryLayout"])
        else:
            enabled = device.get(group, {}).get(xml_name) == "true"
        if enabled:
            out += f"\n\t\t\t| CHIPINFO_FEATURE_{name}"
    return out + ",\n"


def format_memory(layout: Element) -> str:
    """Format the memory layout of a device"""
    # Only the last one is used if several start at the same address
    by_start = {
        num(memory, "start"): (name, memory) for name, memory in sorted(layout.items())
    }
    out = "\t\t.memory\t\t= {\n"
    for start, (name, memory) in sorted(by_start.items(), reverse=True):
        out += (
            "\t\t\t{\n"
            f'\t\t\t\t.name\t\t= "{name}",\n'
            f"\t\t\t\t.type\t\t= CHIPINFO_MEMTYPE_{memory.get('type', 'Flash').upper()},\n"
            f"\t\t\t\t.bits\t\t= {num(memory, 'bits')},\n"
            f"\t\t\t\t.mapped\t\t= {int(memory.get('mapped') == 'true')},\n"
            f"\t\t\t\t.size\t\t= {num(memory, 'size')},\n"
            f"\t\t\t\t.offset\t\t= 0x{start:05x},\n"
            f"\t\t\t\t.seg_size\t= {num(memory, 'segmentSize')},\n"
            "\t\t\t\t.bank_size\t= 0 /* no info */,\n"
            f"\t\t\t\t.banks\t\t= {num(memory, 'banks')},\n"
            "\t\t\t},\n"
        )
    return out + "\t\t\t{0}\n\t\t},\n"


def format_device(
    device: Element, functions: dict[str, int], funclets: dict[str, Funclet]
) -> str:
    """Format a device as an entry of chipinfo_db"""
    name = device["description"]
    mask = device["idMask"]
    with_range = num(mask, "maxRevision") != 0
    # mspdebug ignores the masks when matching a range
    if with_range and (num(mask, "revision"), num(mask, "maxRevision")) != (0xFF, 0xFF):
        sys.exit(f"error: {name}: unsupported mask for the revision range")

    voltage = device.get("voltageInfo", {})
    power = device.get("powerSettings", {})

    out = f'\t{{\n\t\t.name\t\t= "{name}",\n\t\t.bits\t\t= {num(device, "bits")},\n'
    out += f"\t\t.psa\t\t= CHIPINFO_PSA_{device.get('psa', 'Regular').upper()},\n"
    out += format_clocks(device.get("clockInfo", {}))
    out += format_id("id", device["idCode"], with_range)
    out += format_id("id_mask", mask, False)
    out += "\t\t.eem\t\t= { /* no info */ },\n\t\t.voltage\t= {\n"
    for xml_name, field in VOLTAGE_FIELDS:
        out += f"\t\t\t{field}= {num(voltage, xml_name)},\n"
    out += f"\t\t\t.has_test_vpp\t= {int(voltage.get('testVpp') == 'true')},\n\t\t}},\n"
    out += format_functions(device.get("functionMap", {}), functions)
    for kind in ("erase", "write"):
        funclet = device.get("funcletMap", {}).get(kind + "Funclet")
        if funclet:
            out += f"\t\t.v3_{kind}\t= &{funclets[funclet].name},\n"
    out += format_features(device)
    out += "\t\t.power\t\t= {\n"
    for xml_name, field in POWER_FIELDS:
        out += f"\t\t\t{field}= 0x{num(power, xml_name):05x},\n"
    out += "\t\t},\n"
    out += format_memory(device["memoryLayout"])
    return out + "\t},\n\n"


def generate(package: zipfile.ZipFile) -> str:
    """Generate chipinfo.db from TI's source code package"""

    def read(name: str) -> str:
        return package.read(name).decode("latin-1")

    # The XML files are in a zip archive that is stored as a C array
    match = re.search(r"\[\w*\]\s*=\s*{([^{}]*)}", read(DLL430 + "DeviceDb/devicedb.h"))
    if not match:
        sys.exit("error: device database not found")
    data = bytes(int(b, 0) for b in match[1].replace(",", " ").split())
    devices = DeviceDb(zipfile.ZipFile(io.BytesIO(data))).devices

    defines = dict(
        re.findall(r"#define\s+(VERSION_\w+)\s+(\d+)", read("DLL430_v3/version.h"))
    )
    version = {p: defines["VERSION_" + p] for p in ("MAJOR", "MINOR", "PATCH", "BUILD")}
    version_string = ".".join(version.values())
    functions = parse_functions(read("Bios/include/hal.h"))
    funclets = parse_funclets(read(DLL430 + "FuncletCode.h"))

    out = LICENSE.replace("@VERSION@", version_string)
    for part, value in version.items():
        out += f"#define CI_DLL430_VERSION_{part} {value}\n"
    out += f'#define CI_DLL430_VERSION_STRING "{version_string}"\n\n'

    def funclet_key(funclet: Funclet) -> tuple[int, int, bytes]:
        words = funclet.words
        return len(words), funclet.max_payload, struct.pack(f"<{len(words)}H", *words)

    out += "".join(map(format_funclet, sorted(funclets.values(), key=funclet_key)))
    out += "const struct chipinfo chipinfo_db[] = {"
    out += "".join(format_device(d, functions, funclets) for d in devices)
    return out + "\t{0}\n};\n"


LICENSE = """\
/* MSP430 chip database
 *
 * THIS FILE WAS GENERATED FROM MSP430.DLL v@VERSION@ by tools/gen_chipinfo.py,
 * do not edit it.
 *
 * Copyright (C) 2011 - 2018 Texas Instruments Incorporated - http://www.ti.com/
 *
 *  Redistribution and use in source and binary forms, with or without
 *  modification, are permitted provided that the following conditions
 *  are met:
 *
 *    Redistributions of source code must retain the above copyright
 *    notice, this list of conditions and the following disclaimer.
 *
 *    Redistributions in binary form must reproduce the above copyright
 *    notice, this list of conditions and the following disclaimer in the
 *    documentation and/or other materials provided with the
 *    distribution.
 *
 *    Neither the name of Texas Instruments Incorporated nor the names of
 *    its contributors may be used to endorse or promote products derived
 *    from this software without specific prior written permission.
 *
 *  THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
 *  "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
 *  LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
 *  A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
 *  OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
 *  SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
 *  LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
 *  DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
 *  THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
 *  (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
 *  OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 */

"""


def main() -> None:
    """Entry point"""
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n", maxsplit=1)[0]
    )
    parser.add_argument("package", help="MSPDebugStack_OS_Package_*.zip from TI")
    parser.add_argument("output", help="file to write, e.g. chipinfo.db")
    args = parser.parse_args()

    with zipfile.ZipFile(args.package) as package:
        text = generate(package)
    with open(args.output, "w", encoding="utf-8") as output:
        output.write(text)


if __name__ == "__main__":
    main()
