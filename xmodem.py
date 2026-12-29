#!/usr/bin/env python3
"""
XMODEM Sender for u-blox Module Firmware Updates
================================================

Simple and tested XMODEM-1K sender for u-blox module firmware updates.
Includes robust error handling and buffer management.

Usage: python xmodem.py COM3 firmware.bin [115200]
       python xmodem.py --windowed COM3 firmware.bin [921600]
       python xmodem.py --bootloader COM3 firmware.bin [921600]
       python xmodem.py --module odin-w2 COM3 ODIN-W26X.bin [921600]
       python xmodem.py --module nina-w15 COM3 NINA-W15X-SW-5.0.0-001.bin
       python xmodem.py --version

--windowed uses the windowed XMODEM-1K transfer of the bootloader command line
('w' command, entered with AT+USYBL), which does not wait for the ACK of each
frame, and plain XMODEM-1K ('x') if the bootloader does not support it. See
https://github.com/u-blox/u-connectClient/blob/master/docs/WINDOWED_XMODEM.md

--bootloader is for a module that is already at the '>' prompt of the bootloader
command line, entered with SWITCH_1 and SWITCH_2 pressed during reset. No AT
command is sent, so it does not need u-connectXpress to run on the module. The
prompt is also detected without the option when the module answers AT with it.

--module selects the update procedure. The default, auto, asks the module for
its model (AT+GMM, or ATI0) and uses the matching profile of MODULE_PROFILES:

  ucx       u-connectXpress modules (NORA-W36, NORA-B26/B27, ANNA-B56):
            AT+USYFWUS=<baud>, XMODEM-1K. Used when the type is not known.
  odin-w2   ODIN-W2 (ODIN-W26x): AT+UFWUPD=0,<baud>, which restarts the module
            without an OK, then XMODEM-CRC16 with 128-byte packets. With
            --bootloader the module must be in rescue mode (SWITCH_0 and
            SWITCH_1 grounded during reset), where the baud rate is given in
            hex ('r') and the transfer is started with 'x 0x8010000'.
  nina-w15  NINA-W13 and NINA-W15: AT+UFWUPD=0,<baud>,<id>,<size>,<signature>,
            <name>,rwx with the signature of the -SI- text file of the software
            package (--signature), then XMODEM-CRC16 with 128-byte packets.
"""

import os
import struct
import sys
import time

# Tool version. Kept in sync with the u-connectXpress user guide and the
# latest u-blox module firmware release that this tool has been validated
# against.
__version__ = "3.6.0"

# `serial` (pyserial) is imported lazily inside main() so that `--version`
# and the usage banner work without requiring pyserial to be installed.
serial = None  # type: ignore

# Update procedure per module family. "match" are the prefixes of the model
# that the module reports with AT+GMM or ATI0. Add an entry for another first generation
# module after checking its system integration manual.
#   entry:      "usyfwus"        AT+USYFWUS=<baud>, answered with OK
#               "ufwupd"         AT+UFWUPD=0,<baud>, the module restarts without an OK
#               "ufwupd-signed"  AT+UFWUPD=0,<baud>,<id>,<size>,<signature>,<name>,<flags>
#   block_size: XMODEM packet size, 1024 (XMODEM-1K) or 128
#   baud_rates: allowed transfer baud rates, None for no check
#   prompt:     "ucx" or "odin-w2" bootloader prompt for --bootloader, None if not supported
MODULE_PROFILES = {
    "ucx": {
        "match": (),
        "entry": "usyfwus",
        "block_size": 1024,
        "baud_rates": None,
        "prompt": "ucx",
    },
    "odin-w2": {
        "match": ("ODIN-W2",),
        "entry": "ufwupd",
        "block_size": 128,
        "baud_rates": (115200, 230400, 460800, 921600),
        "prompt": "odin-w2",
    },
    "nina-w15": {
        "match": ("NINA-W13", "NINA-W15"),
        "entry": "ufwupd-signed",
        "block_size": 128,
        "baud_rates": (115200, 230400, 460800, 921600),
        "prompt": None,
    },
}
DEFAULT_MODULE = "ucx"
SIGNED_NAME_MAX = 22


def detect_module(module_type):
    """Return the profile name for the model that AT+GMM or ATI0 reports."""
    for name, profile in MODULE_PROFILES.items():
        if any(module_type.upper().startswith(prefix) for prefix in profile["match"]):
            return name
    return DEFAULT_MODULE


def low_latency(port, name):
    """Shorten the wait for the short replies (ACK) of the module on FTDI adapters.

    The FTDI latency timer is 16 ms by default, which is added to every packet.
    On Linux the port is set to low latency. On Windows the timer is a driver
    setting that needs administrator rights, so only a hint is printed.
    """
    try:
        if sys.platform.startswith("linux"):
            port.set_low_latency_mode(True)
        elif sys.platform == "win32":
            import winreg
            root = r"SYSTEM\CurrentControlSet\Enum\FTDIBUS"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as bus:
                for index in range(winreg.QueryInfoKey(bus)[0]):
                    key = root + "\\" + winreg.EnumKey(bus, index) + r"\0000\Device Parameters"
                    try:
                        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as parameters:
                            if winreg.QueryValueEx(parameters, "PortName")[0].upper() != name.upper():
                                continue
                            latency = winreg.QueryValueEx(parameters, "LatencyTimer")[0]
                    except OSError:
                        continue
                    if latency > 2:
                        print(f"Note: The FTDI latency timer of {name} is {latency} ms, which slows the transfer down.")
                        print("      Set it to 1 in Device Manager (Port Settings, Advanced), or as administrator:")
                        print(f'      reg add "HKLM\\{key}" /v LatencyTimer /t REG_DWORD /d 1 /f')
                    return
    except Exception:
        pass  # Not an FTDI adapter, or not supported: the transfer works without it


def read_model(port):
    """Ask the module for its model with AT+GMM, or ATI0. Returns "" if it does not tell."""
    for command in (b"AT+GMM\r", b"ATI0\r"):
        port.reset_input_buffer()
        port.write(command)
        time.sleep(0.5)
        text = port.read(64).decode('utf-8', errors='replace')
        if "OK" not in text:
            continue
        for line in text.splitlines():
            line = line.strip().strip('"')
            if line and line != "OK" and not line.upper().startswith("AT"):
                return line
    return ""


def read_signature(firmware_file, signature_file=None):
    """Return the base64 signature of a signed image, or None.

    Without signature_file the -SI- text file next to the image is used:
    NINA-W15X-SW-4.0.0-006.bin has NINA-W15X-SI-4.0.0-006.txt.
    """
    if signature_file is None:
        directory, name = os.path.split(firmware_file)
        stem = os.path.splitext(name)[0]
        if "-SW-" not in stem:
            return None
        signature_file = os.path.join(directory, stem.replace("-SW-", "-SI-") + ".txt")
    if not os.path.exists(signature_file):
        return None
    with open(signature_file, "r", encoding="ascii", errors="ignore") as f:
        return "".join(f.read().split())

class XModemSender:
    # XMODEM Protocol Constants
    SOH = 0x01  # Start of Header (128-byte blocks)
    STX = 0x02  # Start of Text (1K blocks)
    EOT = 0x04  # End of Transmission
    ACK = 0x06  # Acknowledge
    NAK = 0x15  # Negative Acknowledge
    CAN = 0x18  # Cancel
    C   = 0x43  # Request CRC mode ('C')

    def __init__(self, port, baudrate=115200, debug=False):
        self.serial = serial.Serial(port, baudrate, timeout=15)
        self.debug = debug

    # Windowed XMODEM through the bootloader command line interface (CLI)
    BLOCK_SIZE = 1024
    MAX_WINDOW = 127  # The receiver tells frames up to 127 behind from new ones
    WINDOW_TIMEOUT = 3  # Seconds without a reply before frames are resent
    FIRST_TIMEOUT = 30  # First frame and EOT: flash erase, image check
    MAX_ERRORS = 10
    EOT_TRIES = 3
    CLI_TIMEOUT = 3
    CLI_FINISH_TIMEOUT = 30

    # ODIN-W2: XMODEM-CRC16 with 128-byte packets, application at 0x08010000
    ODIN_W2_BLOCK_SIZE = 128
    ODIN_W2_ADDRESS = 0x08010000

    def send_file(self, filename, close=True, block_size=1024):
        """Send file using XMODEM-1K, or XMODEM with 128-byte blocks"""
        if not os.path.exists(filename):
            print(f"Error: File '{filename}' not found")
            return False

        file_size = os.path.getsize(filename)
        total_blocks = (file_size + block_size - 1) // block_size

        print(f"Sending file: {filename}")
        print(f"File size: {file_size} bytes")
        print(f"Total blocks: {total_blocks}")
        print(f"Protocol: XMODEM{'-1K' if block_size == 1024 else ''} with CRC-16, {block_size}-byte blocks")

        # Wait for receiver ready signal
        if not self._wait_for_start():
            return False

        # Send all blocks
        with open(filename, 'rb') as f:
            block_number = 1

            for block_index in range(total_blocks):
                data = f.read(block_size)
                if len(data) < block_size:
                    data += b'\x1A' * (block_size - len(data))  # Pad with SUB

                if not self._send_block(block_number, data):
                    print(f"\nError: Failed to send block {block_number}")
                    return False

                # NOTE: Do NOT sleep after block 1. The ACK for block 1 is only
                # emitted by the bootloader once the flash erase has completed
                # and the block has been written. Adding a delay here exceeds
                # the bootloader's inter-block timeout and causes it to NAK,
                # then abort and reset the module.

                progress = (block_index + 1) * 100 // total_blocks
                print(f"\rProgress: {progress:3d}% ({block_index + 1}/{total_blocks} blocks)",
                      end='', flush=True)

                # Increment block number with natural 8-bit wraparound
                block_number = (block_number + 1) % 256

        print()  # newline after progress bar

        # Send End of Transmission
        return self._send_eot(close)

    def send_file_cli(self, filename, windowed=True, baudrate=None):
        """Send file through the bootloader CLI, entered with AT+USYBL or with
        SWITCH_1 and SWITCH_2.

        Uses windowed XMODEM-1K ('w') with the window that the bootloader
        reports, or XMODEM-1K ('x') if windowed is False or the bootloader
        answers ERROR to 'w'. With baudrate the bootloader is first told to
        change its baud rate ('r'). The module is restarted with 'q' when the
        bootloader accepts the image.
        """
        if not os.path.exists(filename):
            print(f"Error: File '{filename}' not found")
            return False

        if not self._cli_prompt():
            print("Error: No bootloader prompt")
            return False

        if baudrate and baudrate != self.serial.baudrate:
            print(f"Changing the bootloader baud rate to {baudrate}...")
            self.serial.write(f"r {baudrate}\r".encode())
            self.serial.flush()
            time.sleep(0.5)
            self.serial.baudrate = baudrate
            self.serial.reset_input_buffer()
            if not self._cli_prompt():
                print(f"Error: No bootloader prompt at {baudrate} baud")
                return False

        window = self._cli_command(b"w\r", "C", self.CLI_TIMEOUT) if windowed else 0
        if window >= 2:
            ok = self._send_windowed(filename, min(window, self.MAX_WINDOW))
        else:
            if windowed:
                print("Bootloader has no windowed transfer, using XMODEM-1K")
                self._cli_wait_for("> ", self.CLI_TIMEOUT)
            self.serial.write(b"x\r")
            self.serial.flush()
            ok = self.send_file(filename, close=False)
        if not ok:
            return False

        # The bootloader checks the image, answers OK or ERROR and gives the prompt
        if self._cli_wait_for("> ", self.CLI_FINISH_TIMEOUT) < 0:
            print("Error: The bootloader rejected the image")
            return False
        self.serial.write(b"q\r")
        self.serial.flush()
        return True

    def send_file_odin_w2_cli(self, filename, baudrate=None):
        """Send file to an ODIN-W2 in rescue mode ('>' prompt of its bootloader).

        The baud rate is changed with 'r <hex>', the transfer is started with
        'x <address>' and the module is restarted with 'q'.
        """
        if not os.path.exists(filename):
            print(f"Error: File '{filename}' not found")
            return False

        if not self._odin_w2_prompt():
            print("Error: No bootloader prompt")
            return False

        if baudrate and baudrate != self.serial.baudrate:
            print(f"Changing the bootloader baud rate to {baudrate}...")
            self.serial.write(f"r {baudrate:X}\r".encode())
            self.serial.flush()
            time.sleep(0.5)
            self.serial.baudrate = baudrate
            self.serial.reset_input_buffer()
            if not self._odin_w2_prompt():
                print(f"Error: No bootloader prompt at {baudrate} baud")
                return False

        self.serial.write(f"x 0x{self.ODIN_W2_ADDRESS:X}\r".encode())
        self.serial.flush()
        if not self.send_file(filename, close=False, block_size=self.ODIN_W2_BLOCK_SIZE):
            return False
        time.sleep(0.5)
        self.serial.write(b"q\r")
        self.serial.flush()
        return True

    def _odin_w2_prompt(self):
        """Send CR until the ODIN-W2 bootloader answers with its '>' prompt."""
        return (self._cli_command(b"\r", ">", self.CLI_TIMEOUT) >= 0
                or self._cli_command(b"\r", ">", self.CLI_TIMEOUT) >= 0)

    def _read_byte(self, deadline):
        """Read one byte before the deadline (time.monotonic()), or None."""
        while time.monotonic() < deadline:
            self.serial.timeout = 0.05
            char = self.serial.read(1)
            if char:
                return char[0]
        return None

    def _cli_wait_for(self, end, timeout):
        """Read the bootloader CLI until it sends `end`.

        Returns the window of a "W<n>" line before it, 0 without one and -1 on
        ERROR or a timeout.
        """
        line = ""
        window = 0
        deadline = time.monotonic() + timeout
        while True:
            byte = self._read_byte(deadline)
            if byte is None:
                return -1
            char = chr(byte)
            if char == "\n":
                if line.startswith("W") and line[1:].strip().isdigit():
                    window = int(line[1:])
                line = ""
                continue
            line += char
            if line.endswith(end):
                return window
            if "ERROR" in line:
                return -1

    def _cli_prompt(self):
        """Send CR until the bootloader CLI answers with its prompt."""
        # The first CR may hit a stray byte and give ERROR before the prompt
        return (self._cli_command(b"\r", "> ", self.CLI_TIMEOUT) >= 0
                or self._cli_command(b"\r", "> ", self.CLI_TIMEOUT) >= 0)

    def _cli_command(self, command, end, timeout):
        self.serial.write(command)
        self.serial.flush()
        return self._cli_wait_for(end, timeout)

    def _read_reply(self, timeout):
        """Read a reply of the windowed transfer.

        Returns (ACK or NAK, frame number), (CAN, None) or (None, None) on a
        timeout. Other bytes, like the 'C' sent before the first frame, are
        skipped. After a broken ACK or NAK a CAN may be its frame number, so it
        is skipped.
        """
        reply = []
        suspect = 0
        deadline = time.monotonic() + timeout
        while True:
            byte = self._read_byte(deadline)
            if byte is None:
                return None, None
            reply.append(byte)
            if reply[0] == self.CAN and suspect == 0:
                return self.CAN, None
            if reply[0] not in (self.ACK, self.NAK):
                reply = []
                suspect = max(suspect - 1, 0)
            elif len(reply) == 3:
                if reply[1] ^ reply[2] == 0xFF:
                    return reply[0], reply[1]
                reply = reply[1:]
                suspect = 2

    def _write_frame(self, file, index):
        """Send frame number index + 1. Frames are rebuilt from the file when resent."""
        file.seek(index * self.BLOCK_SIZE)
        data = file.read(self.BLOCK_SIZE)
        data += b'\x1A' * (self.BLOCK_SIZE - len(data))  # Pad with SUB
        number = (index + 1) & 0xFF
        frame = bytes([self.STX, number, number ^ 0xFF]) + data
        frame += struct.pack('>H', self._calculate_crc16(data))
        self.serial.write(frame)

    def _send_windowed(self, filename, window):
        """Send the file with up to `window` frames unacknowledged."""
        file_size = os.path.getsize(filename)
        count = (file_size + self.BLOCK_SIZE - 1) // self.BLOCK_SIZE
        if count == 0:
            print("Error: The file is empty")
            return False

        print(f"Sending file: {filename}")
        print(f"File size: {file_size} bytes")
        print(f"Total blocks: {count}")
        print(f"Protocol: Windowed XMODEM-1K with CRC-16, window {window}")

        # Frame indexes: base is the oldest unacknowledged one, sent the next to send
        base = 0
        sent = 0
        errors = 0
        with open(filename, 'rb') as f:
            while base < count:
                # The first frame is sent alone: it selects the slot, which may be erased first
                limit = 1 if base == 0 else window
                while sent < count and sent - base < limit:
                    self._write_frame(f, sent)
                    sent += 1
                self.serial.flush()

                reply, number = self._read_reply(self.FIRST_TIMEOUT if base == 0 else self.WINDOW_TIMEOUT)
                if self.debug:
                    print(f"\n[DBG] reply {reply} frame {number}, base {base + 1}, next {sent + 1}")
                if reply == self.CAN:
                    print("\nTransfer cancelled by receiver")
                    return False
                if reply is not None:
                    # Frame n is the one at index n - 1, counted from base modulo 256
                    ahead = (number - (base + 1)) & 0xFF
                    if reply == self.ACK:
                        if ahead < sent - base:
                            base += ahead + 1
                            errors = 0
                            print(f"\rProgress: {base * 100 // count:3d}% ({base}/{count} blocks)",
                                  end='', flush=True)
                        continue  # Other ACKs are replies to resent frames
                    if ahead > sent - base:
                        continue
                    if ahead > 0:
                        # A NAK also tells that the frames before it are received
                        base += ahead
                        errors = 0
                errors += 1
                if errors >= self.MAX_ERRORS:
                    self.serial.write(bytes([self.CAN] * 3))
                    self.serial.flush()
                    print(f"\nToo many errors at block {base + 1}")
                    return False
                if self.debug:
                    print(f"\n[XMODEM] Resending from block {base + 1}")
                sent = base

        print()  # newline after progress bar

        # EOT is acknowledged with the number after the last frame
        for _attempt in range(self.EOT_TRIES):
            self.serial.write(bytes([self.EOT]))
            self.serial.flush()
            while True:
                reply, number = self._read_reply(self.FIRST_TIMEOUT)
                if reply is None:
                    break
                if reply == self.CAN:
                    print("Transfer cancelled by receiver")
                    return False
                if reply == self.ACK and number == (count + 1) & 0xFF:
                    print("[XMODEM] Transfer completed successfully")
                    return True
        print("[XMODEM] Failed to get EOT acknowledgment")
        return False

    def _wait_for_start(self):
        """Wait for receiver ready signal"""
        print("Waiting for receiver ready signal...")

        # Clear buffers
        self.serial.reset_input_buffer()
        self.serial.reset_output_buffer()

        for _attempt in range(60):  # 60 second timeout
            char = self.serial.read(1)
            if char and self.debug:
                print(f"[DBG] start-signal byte 0x{char.hex()}")
            if char == bytes([self.C]):
                print("Receiver ready (CRC mode)")
                return True
            elif char == bytes([self.NAK]):
                print("Receiver ready (checksum mode)")
                return True
            elif char == bytes([self.CAN]):
                print("Transfer cancelled by receiver")
                return False
            elif char:
                if self.debug:
                    print(f"Unexpected response: 0x{char.hex()}")
                time.sleep(0.1)
                self.serial.reset_input_buffer()

            time.sleep(1)

        print("Timeout waiting for start signal")
        return False

    def _send_block(self, block_num, data):
        """Send a single XMODEM block (1K or 128 bytes) with retries"""
        block_complement = (~block_num) & 0xFF  # Bitwise complement for XMODEM protocol
        header = self.STX if len(data) == 1024 else self.SOH

        # Block 1 may take several seconds while the bootloader erases flash;
        # subsequent blocks are normally acknowledged within ~100 ms.
        original_timeout = self.serial.timeout
        block_timeout = 30 if block_num == 1 else 3

        try:
            for retry in range(10):
                if retry > 0 and self.debug:
                    print(f"\n[XMODEM] Retrying block {block_num} (try {retry + 1}/10)")

                # Build block: STX or SOH + block_num + complement + data + CRC16
                block = bytes([header, block_num, block_complement]) + data
                crc = self._calculate_crc16(data)
                block += struct.pack('>H', crc)
                if self.debug:
                    print(f"[DBG] send block {block_num} (try {retry + 1}), {len(block)} bytes, crc=0x{crc:04X}")

                # Pre-send flush for block 2: bootloader may still have garbage in buffer
                if block_num == 2 and retry == 0:
                    self.serial.reset_input_buffer()

                # Send block
                self.serial.timeout = block_timeout
                self.serial.write(block)
                self.serial.flush()

                # Wait for response
                response = self.serial.read(1)
                if self.debug and response:
                    print(f"[DBG] block {block_num} response 0x{response.hex()}")
                if response == bytes([self.ACK]):
                    return True
                elif response == bytes([self.NAK]):
                    if self.debug and retry > 0:
                        print(f"[XMODEM] NAK received for block {block_num}")
                    time.sleep(0.1)
                    self.serial.reset_input_buffer()
                    continue
                elif response == bytes([self.CAN]):
                    print("\nTransfer cancelled by receiver")
                    return False
                else:
                    if self.debug and response:
                        print(f"\n[XMODEM] Unexpected response for block {block_num}: {response.hex()}")
                    elif self.debug:
                        print(f"\n[XMODEM] Timeout waiting for response on block {block_num}")
                    time.sleep(0.1)
                    self.serial.reset_input_buffer()
                    continue

            print(f"\nBlock {block_num} failed after 10 retries")
            return False
        finally:
            self.serial.timeout = original_timeout

    def _send_eot(self, close=True):
        """Send End of Transmission"""
        print("[XMODEM] Sending EOT")
        for _attempt in range(10):
            self.serial.write(bytes([self.EOT]))
            self.serial.flush()

            response = self.serial.read(1)
            if response == bytes([self.ACK]):
                print("[XMODEM] Transfer completed successfully")
                if close:
                    self.serial.close()
                return True
            else:
                if self.debug and response:
                    print(f"[XMODEM] Unexpected EOT response: 0x{response.hex()}")
                elif self.debug:
                    print("[XMODEM] Timeout waiting for EOT response")
            time.sleep(1)

        print("[XMODEM] Failed to get EOT acknowledgment")
        return False

    def _calculate_crc16(self, data):
        """Calculate CRC-16 for XMODEM (CCITT polynomial 0x1021)"""
        crc = 0x0000
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                if crc & 0x8000:
                    crc = (crc << 1) ^ 0x1021
                else:
                    crc <<= 1
                crc &= 0xFFFF
        return crc


def ublox_firmware_update(port, firmware_file, baudrate=115200, debug=False, windowed=False,
                          bootloader=False, module="auto", signature_file=None, image_id=0):
    """Update u-blox module firmware using XMODEM-1K.

    With windowed=True the bootloader CLI is entered with AT+USYBL and the
    windowed transfer is used if the bootloader supports it.

    With bootloader=True the module must already be at the prompt of the
    bootloader CLI (SWITCH_1 and SWITCH_2 pressed during reset) and no AT
    command is sent. The prompt is also detected when bootloader is False.

    module is a name of MODULE_PROFILES, or "auto" to ask the module for its
    model with AT+GMM. A module at the bootloader prompt cannot be asked, so auto
    is then the u-connectXpress profile. signature_file and image_id are for
    the modules that take a signed image.
    """
    print(f"u-blox Module Firmware Update Tool v{__version__}")
    print("=" * 40)
    if debug:
        print("[DBG] debug logging enabled")
    if module != "auto" and module not in MODULE_PROFILES:
        print(f"Error: Unknown module '{module}', use auto or one of {', '.join(MODULE_PROFILES)}")
        return False

    try:
        # Step 1: Send AT command to enter XMODEM mode
        print("Connecting to module...")
        print(f"Opening serial port: {port}")
        at_serial = serial.Serial(port, 115200, timeout=5)
        low_latency(at_serial, port)

        # Wait for module to be ready (opening port toggles DTR which may reset the module)
        print("Waiting for module ready...")
        time.sleep(0.5)
        at_serial.reset_input_buffer()

        module_ready = False
        for probe in range(0 if bootloader else 10):
            at_serial.write(b"AT\r")
            time.sleep(0.5)
            probe_resp = at_serial.read(64)
            # Decode for human-readable output (strip trailing CR/LF noise)
            probe_text = probe_resp.decode('utf-8', errors='replace').strip()
            print(f"Probe {probe + 1}: {probe_text}")
            if b"OK" in probe_resp:
                module_ready = True
                break
            if probe_resp.endswith(b"> ") or (module == "odin-w2" and probe_resp.rstrip().endswith(b">")):
                # The bootloader CLI answers AT with ERROR and its prompt
                bootloader = True
                break
            time.sleep(1)
            at_serial.reset_input_buffer()

        if not module_ready and not bootloader:
            print("Error: Module not responding to AT commands")
            at_serial.close()
            return False

        if module == "auto":
            module = DEFAULT_MODULE
            if module_ready:
                model = read_model(at_serial)
                if model:
                    module = detect_module(model)
                    print(f"Module: {model}")
        profile = MODULE_PROFILES[module]
        print(f"Update procedure: {module}")

        def refuse(message):
            print(f"Error: {message}")
            at_serial.close()
            return False

        if profile["baud_rates"] and baudrate not in profile["baud_rates"]:
            return refuse(f"The baud rate for {module} must be one of {profile['baud_rates']}")
        if windowed and profile["entry"] != "usyfwus":
            return refuse(f"{module} has no windowed transfer")
        if bootloader and profile["prompt"] is None:
            return refuse(f"The bootloader prompt of {module} is not supported, update with AT commands")
        signature = None
        if profile["entry"] == "ufwupd-signed" and not bootloader:
            signature = read_signature(firmware_file, signature_file)
            if not signature:
                return refuse("No signature. Give the -SI- text file of the software package with --signature")
            if not os.path.exists(firmware_file):
                return refuse(f"File '{firmware_file}' not found")

        xmodem = XModemSender.__new__(XModemSender)
        xmodem.serial = at_serial
        xmodem.debug = debug

        if bootloader and profile["prompt"] == "odin-w2":
            print("Module is in the bootloader, no AT command is sent")
            print(f"Starting XMODEM transfer at {baudrate} baud...")
            success = xmodem.send_file_odin_w2_cli(firmware_file, baudrate)
            at_serial.close()
        elif bootloader:
            # The bootloader CLI restarts the module after 10 s without a command
            print("Module is in the bootloader, no AT command is sent")
            print(f"Starting XMODEM-1K transfer at {baudrate} baud...")
            success = xmodem.send_file_cli(firmware_file, windowed, baudrate)
            at_serial.close()
        elif profile["entry"] in ("ufwupd", "ufwupd-signed"):
            # The module restarts into its bootloader without answering OK
            command = f"AT+UFWUPD=0,{baudrate}"
            if signature:
                name = os.path.splitext(os.path.basename(firmware_file))[0][:SIGNED_NAME_MAX]
                command += f",{image_id},{os.path.getsize(firmware_file)},{signature},{name},rwx"
            print(f"Entering the bootloader at {baudrate} baud (AT+UFWUPD)...")
            at_serial.write((command + "\r").encode())
            at_serial.flush()
            time.sleep(1)
            print(f"Starting XMODEM transfer at {baudrate} baud...")
            at_serial.baudrate = baudrate
            at_serial.reset_input_buffer()
            success = xmodem.send_file(firmware_file, block_size=profile["block_size"])
        else:
            if windowed:
                print(f"Entering the bootloader at {baudrate} baud...")
                # The bootloader CLI restarts the module after 10 s without a command
                at_serial.timeout = 1
                at_serial.write(f"AT+USYBL={baudrate}\r".encode())
            else:
                print(f"Entering XMODEM mode at {baudrate} baud...")
                at_serial.write(f"AT+USYFWUS={baudrate}\r".encode())

            response = at_serial.read(100)
            if b"OK" not in response:
                print(f"Warning: Unexpected response: {response}")

            time.sleep(2)

            # Step 2: Change baud rate in-place (no close/reopen to avoid DTR/RTS toggle resetting the module)
            print(f"Starting XMODEM-1K transfer at {baudrate} baud...")
            at_serial.baudrate = baudrate
            at_serial.reset_input_buffer()

            if windowed:
                success = xmodem.send_file_cli(firmware_file)
                at_serial.close()
            else:
                success = xmodem.send_file(firmware_file)
        if success:
            print("\nFirmware update completed successfully!")
            # Step 3: Check new firmware version
            print("Checking firmware version...")
            time.sleep(5)

            for attempt in range(6):
                try:
                    check_serial = serial.Serial(port, 115200, timeout=5)
                    check_serial.write(b"AT+GMR\r")
                    time.sleep(1)
                    response = check_serial.read(200)
                    check_serial.close()

                    if response and b"OK" in response:
                        version_lines = response.decode('utf-8', errors='ignore').strip().split('\n')
                        for line in version_lines:
                            # Skip the echo and unsolicited lines like +STARTUP
                            line = line.strip()
                            if line and line != 'OK' and not line.startswith(('AT', '+')):
                                print(f"Firmware version: {line}")
                                return True
                        break
                except Exception:
                    print(f"Module restarting (attempt {attempt + 1}/6)...")
                    if attempt < 5:
                        time.sleep(5)

            return True
        else:
            print("\nFirmware update failed!")
            return False

    except Exception as e:
        print(f"Error: {e}")
        return False


def main():
    args = sys.argv[1:]

    # --version / -v: print version and exit
    if args and args[0] in ("--version", "-v"):
        print(f"ucx-xmodem {__version__}")
        return 0

    debug = False
    windowed = False
    bootloader = False
    module = "auto"
    signature_file = None
    flags = ("--debug", "-d", "--windowed", "-w", "--bootloader", "-b")
    values = ("--module", "-m", "--signature", "-s")
    while args and (args[0] in flags or (args[0] in values and len(args) > 1)):
        if args[0] in ("--debug", "-d"):
            debug = True
        elif args[0] in ("--windowed", "-w"):
            windowed = True
        elif args[0] in ("--module", "-m"):
            module = args.pop(1).lower()
        elif args[0] in ("--signature", "-s"):
            signature_file = args.pop(1)
        else:
            bootloader = True
        args.pop(0)

    if len(args) < 2:
        print(f"XMODEM Sender for u-blox Module Firmware Updates (v{__version__})")
        print("Usage: python xmodem.py [--debug|-d] [--windowed|-w] [--bootloader|-b] [--module|-m <name>] [--signature|-s <file>] <port> <firmware_file> [baud_rate]")
        print("       python xmodem.py --version")
        print("")
        print("Options:")
        print("  --debug, -d      Verbose protocol logging for troubleshooting")
        print("  --windowed, -w   Windowed XMODEM-1K through the bootloader (AT+USYBL), if it supports it")
        print("  --bootloader, -b Module is at the bootloader prompt (SWITCH_1 and SWITCH_2), no AT command is sent")
        print(f"  --module, -m     Update procedure: auto (default, asks the module), {', '.join(MODULE_PROFILES)}")
        print("  --signature, -s  Signature file (-SI- text file) of a signed image, default: next to the image")
        print("  --version, -v    Print tool version and exit")
        print("")
        print("Examples:")
        print("  python xmodem.py COM3 firmware.bin")
        print("  python xmodem.py COM3 firmware.bin 115200")
        print("  python xmodem.py --windowed COM3 firmware.bin 921600")
        print("  python xmodem.py --bootloader COM3 firmware.bin 921600")
        print("  python xmodem.py COM3 ODIN-W26X.bin 921600                  (ODIN-W2 is detected)")
        print("  python xmodem.py --module odin-w2 --bootloader COM3 ODIN-W26X.bin")
        print("  python xmodem.py COM3 NINA-W15X-SW-5.0.0-001.bin              (signature file next to it)")
        print("  python xmodem.py --debug COM22 firmware.bin")
        return 1

    # Lazy import so --version and usage work without pyserial installed.
    global serial
    try:
        import serial as _serial
        serial = _serial
    except ImportError:
        print("Error: pyserial is required. Install it with: pip install pyserial")
        return 1

    port = args[0]
    firmware_file = args[1]
    baudrate = int(args[2]) if len(args) > 2 else 115200

    success = ublox_firmware_update(port, firmware_file, baudrate, debug=debug, windowed=windowed,
                                    bootloader=bootloader, module=module, signature_file=signature_file)
    return 0 if success else 1


if __name__ == '__main__':
    sys.exit(main())
