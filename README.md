# ucx-xmodem

XMODEM-1K firmware update tools for **u-blox short-range modules** running
**u-connectXpress**. Two reference implementations from the same source of
truth, with identical command-line interface and runtime output:

| Implementation | File | Use when |
|----------------|------|----------|
| **Python** | [`xmodem.py`](xmodem.py) | Quick PC-side updates, scripting, CI |
| **C (Win32)** | [`xmodem.c`](xmodem.c) | Standalone Windows binary, embedding, no Python dependency |

The current release (`VERSION` = **3.6.0**) tracks **u-connectXpress 3.6.0**.
The update procedure (`AT+USYFWUS`, XMODEM-1K) is unchanged since 3.4.0, which
was validated on **NORA-W36** at **115200** and **1 000 000** baud.

---

## Table of contents

- [Supported modules](#supported-modules)
- [Quick start (Python)](#quick-start-python)
- [Quick start (C)](#quick-start-c)
- [Command-line interface](#command-line-interface)
- [How it works](#how-it-works)
- [Versioning policy](#versioning-policy)
- [Troubleshooting](#troubleshooting)
- [Limitations and known issues](#limitations-and-known-issues)
- [Repository layout](#repository-layout)
- [Contributing / reporting issues](#contributing--reporting-issues)
- [See also](#see-also)

---

## Supported modules

Tools are validated against u-blox short-range modules running u-connectXpress:

- **NORA-W36** (Wi-Fi + Bluetooth LE)
- **NORA-B26** (Bluetooth LE Central + Peripheral)
- **NORA-B27** (Bluetooth LE Peripheral only)
- **ANNA-B56** (Bluetooth LE Central + Peripheral)

Any other u-blox module that exposes the `AT+USYFWUS=<baudrate>` AT command
should also work, but only the modules above are CI-validated.

First generation u-connectXpress modules have a different bootloader. The
Python tool detects them and supports **ODIN-W2** (ODIN-W26x, validated on
hardware) and **NINA-W13 / NINA-W15** (not validated on hardware yet), see
[First generation modules](#first-generation-modules---module).

---

## Quick start (Python)

### Requirements

- Python **3.8** or newer
- [pyserial](https://pypi.org/project/pyserial/) — only required to actually
  run a flash; `--version` and `--help` work without it.

### Install

```bash
pip install pyserial
```

### Flash

```bash
# Default baud (115200)
python xmodem.py COM22 NORA-W36X-SW-3.4.0-120.bin

# 1 Mbit (recommended for large images, ~14 s per MB)
python xmodem.py COM22 NORA-W36X-SW-3.4.0-120.bin 1000000

# Linux / macOS
python xmodem.py /dev/ttyUSB0 firmware.bin 1000000
```

---

## Quick start (C)

### Requirements

- Windows (uses `windows.h` / `kernel32`)
- One of:
  - **GCC** (MSYS2 / MinGW-w64), or
  - **MSVC** (`cl.exe`, e.g. from "x64 Native Tools Command Prompt")

> Linux/macOS port: not in this release. The protocol code is portable, only
> the serial-port glue is Win32. Pull requests welcome.

### Compile

GCC / MinGW:

```powershell
gcc -Wall -Wextra -O2 -o xmodem.exe xmodem.c -lkernel32
```

MSVC:

```powershell
cl /nologo /O2 /Fe:xmodem.exe xmodem.c kernel32.lib
```

### Flash

```powershell
# Default baud (115200)
.\xmodem.exe COM22 NORA-W36X-SW-3.4.0-120.bin

# 1 Mbit
.\xmodem.exe COM22 NORA-W36X-SW-3.4.0-120.bin 1000000
```

---

## Command-line interface

Both implementations expose **the same flags, examples, and runtime
messages**. The only intentional difference is the program name in the usage
banner.

```text
Usage: xmodem.exe        [--debug|-d] [--windowed|-w] [--bootloader|-b] <port> <firmware_file> [baud_rate]
       python xmodem.py  [--debug|-d] [--windowed|-w] [--bootloader|-b] [--module|-m <name>] [--signature|-s <file>] <port> <firmware_file> [baud_rate]

Options:
  --debug,      -d  Verbose protocol logging for troubleshooting
  --windowed,   -w  Windowed XMODEM-1K through the bootloader, see below
  --bootloader, -b  Module is at the bootloader prompt, no AT command is sent, see below
  --module,     -m  Update procedure: auto (default), ucx, odin-w2, nina-w15 (Python tool only), see below
  --signature,  -s  Signature file of a signed image (Python tool only), see below
  --version,    -v  Print tool version and exit
```

### Arguments

| Arg              | Description                                              | Default  |
|------------------|----------------------------------------------------------|----------|
| `<port>`         | Serial port (e.g. `COM22`, `/dev/ttyUSB0`)               | required |
| `<firmware_file>`| Path to the firmware `.bin` image                         | required |
| `[baud_rate]`    | Transfer baud (115200, 460800, 921600, 1000000, 3000000) | `115200` |

### Exit codes

| Code | Meaning                                          |
|------|--------------------------------------------------|
| `0`  | Update completed successfully                    |
| `1`  | Argument error or update failed                  |

### Example output (success, normal mode)

```text
u-blox Module Firmware Update Tool v3.6.0
========================================
Connecting to module...
Opening serial port: \\.\COM22
Waiting for module ready...
Probe 1: AT
OK
Entering XMODEM mode at 1000000 baud...
Starting XMODEM-1K transfer at 1000000 baud...
Sending file: NORA-W36X-SW-3.4.0-120.bin
File size: 1417216 bytes
Total blocks: 1384
Protocol: XMODEM-1K with CRC-16
Waiting for receiver ready signal...
Receiver ready (CRC mode)
Progress: 100% (1384/1384 blocks)
[XMODEM] Sending EOT
[XMODEM] Transfer completed successfully

Firmware update completed successfully!
Checking firmware version...
Firmware version: "3.4.0-120"
```

### Example output (`--debug`)

`--debug` adds one line per block plus the response byte, the start-signal
byte, and verbose retry/timeout reasons. Use this when collecting logs for a
support ticket.

```text
[DBG] debug logging enabled
...
[DBG] start-signal byte 0x43
[DBG] send block 1 (try 1), 1029 bytes, crc=0xF9F0
[DBG] block 1 response 0x06
[DBG] send block 2 (try 1), 1029 bytes, crc=0x13F5
[DBG] block 2 response 0x06
...
```

---

## How it works

```
PC                                Module (running u-connectXpress)
 │                                 │
 │── AT\r ──────────────────────▶ │   probe AT mode
 │◀──────────────────── AT\r\nOK  │
 │                                 │
 │── AT+USYFWUS=<baud>\r ───────▶ │   request firmware-update mode
 │◀───────────────────────── OK   │   (module switches to bootloader)
 │── (change PC baud in-place) ─   │
 │                                 │
 │◀─────────────────── 'C' (0x43) │   bootloader requests CRC mode
 │── STX | 0x01 | 0xFE | 1024B | CRC16 ▶│  block 1 (slow: flash erase)
 │◀────────────────── ACK (0x06)  │
 │── STX | 0x02 | 0xFD | 1024B | CRC16 ▶│  block 2
 │◀────────────────── ACK (0x06)  │
 │     ... repeat ...              │
 │── EOT (0x04) ────────────────▶ │
 │◀────────────────── ACK (0x06)  │   image written, module reboots
 │                                 │
 │── AT+GMR\r ──────────────────▶ │   read back new firmware version
 │◀────────────── 3.4.0-120 / OK  │
```

Key implementation choices:

- **No DTR/RTS reset.** The PC keeps the same `HANDLE` / `Serial` object across
  the AT→XMODEM transition and only changes the baud rate in place. Closing
  and reopening would toggle DTR/RTS and reset the module.
- **Block 1 has a 30 s read timeout.** The bootloader only ACKs block 1 *after*
  the flash-erase has finished. Earlier versions of this tool slept 3 s
  between block 1 and block 2 — that exceeded the bootloader's inter-block
  timeout and caused `+STARTUP` reboot loops. Fixed in 3.4.0.
- **XMODEM-1K + CRC-16/CCITT** (poly `0x1021`, init `0x0000`).
- **Up to 10 retries per block.** A failed block is re-sent unchanged.
- **Pre-block-2 input flush** clears any residual bytes the bootloader
  emitted after the long block-1 wait.

### Windowed XMODEM (`--windowed`)

Plain XMODEM waits for the ACK of each block before it sends the next one, so
each block also costs a round trip through the USB UART of the PC. Bootloaders
with the `w` command accept a window of unacknowledged blocks instead, which
makes the update considerably faster at high baud rates. The protocol is
described in
[WINDOWED_XMODEM.md](https://github.com/u-blox/u-connectClient/blob/master/docs/WINDOWED_XMODEM.md)
of u-blox/u-connectClient.

With `--windowed` the tools:

1. Enter the bootloader command line with `AT+USYBL=<baud>` instead of
   `AT+USYFWUS=<baud>` and wait for the `> ` prompt.
2. Send `w`. The bootloader answers `W<window>` and `C`; the tool then keeps up
   to `<window>` blocks unacknowledged. Block 1 is sent alone, as it starts the
   flash erase.
3. Fall back to plain XMODEM-1K (`x`) if the bootloader answers `ERROR` to `w`.
4. Wait for `OK` and the prompt after the transfer, and restart the module with
   `q`. `ERROR` means that the bootloader rejected the image.

Replies carry the block number: `ACK <n> <0xFF - n>` acknowledges all blocks up
to `n`, `NAK <n> <0xFF - n>` asks the tool to resend from block `n`. The tool
gives up with `CAN CAN CAN` after 10 NAKs or timeouts in a row.

`test_xmodem.py` runs the Python sender against a simulated bootloader
(`python -m unittest test_xmodem`): a bad block, a lost ACK, block numbers that
wrap after 255, the fallback, NAKs until it gives up, a cancel and a rejected
image. The windowed mode of both tools has not been run on hardware yet.

### Module at the bootloader prompt (`--bootloader`)

The default and `--windowed` modes start with AT commands, so they need
u-connectXpress to run on the module. A module that has no working
u-connectXpress software, or that runs other software, is updated from the
bootloader command line instead: reset the module with `SWITCH_1` and
`SWITCH_2` pressed and start the tool within 10 seconds, as the bootloader
restarts the module after 10 seconds without a command.

```bash
python xmodem.py --bootloader COM22 NORA-W36X-SW-3.4.0-120.bin
python xmodem.py --bootloader COM22 NORA-W36X-SW-3.4.0-120.bin 921600
```

With `--bootloader` the tools:

1. Open the port at 115200 baud, send no AT command, send CR and wait for the
   `> ` prompt.
2. Send `r <baud>` if another baud rate is given, change the baud rate of the
   PC and wait for the prompt again.
3. Send `x` and transfer the image with XMODEM-1K, or `w` with `--windowed`.
4. Wait for `OK` and the prompt after the transfer, and restart the module with
   `q`. `ERROR` means that the bootloader rejected the image.

The prompt is also detected without the option: when the `AT` probe is answered
with the bootloader prompt instead of `OK`, the tools continue from step 2.

`test_xmodem.py` covers this mode against the simulated bootloader. It has not
been run on hardware yet; that includes the baud rate change with `r`.

### First generation modules (`--module`)

The first generation of u-connectXpress modules is updated through another
bootloader than the modules above. The Python tool has a profile per module
family (`MODULE_PROFILES` in `xmodem.py`) and selects it from the model that
the module reports with `AT+GMM` (or `ATI0`). `--module <name>` selects it by
hand, which is needed with `--bootloader` since a module at the bootloader
prompt cannot be asked. A model that is not known gets the `ucx` profile, so
the modules above are updated as before.

| Profile | Modules | Entered with | Packets | Baud rates |
|---|---|---|---|---|
| `ucx` | NORA-W36, NORA-B26/B27, ANNA-B56 | `AT+USYFWUS=<baud>`, answered with `OK` | XMODEM-1K | 115200 to 3000000 |
| `odin-w2` | ODIN-W2 (ODIN-W26x) | `AT+UFWUPD=0,<baud>`, the module restarts without an `OK` | XMODEM-CRC16, 128 bytes | 115200, 230400, 460800, 921600 |
| `nina-w15` | NINA-W13, NINA-W15 | `AT+UFWUPD=0,<baud>,<id>,<size>,<signature>,<name>,rwx` | XMODEM-CRC16, 128 bytes | 115200, 230400, 460800, 921600 |

No flow control is used during the update. `--windowed` is for the `ucx`
profile only.

```bash
python xmodem.py COM22 ODIN-W26X.bin 921600                          # ODIN-W2 is detected
python xmodem.py --module odin-w2 --bootloader COM22 ODIN-W26X.bin 921600   # rescue mode
python xmodem.py COM22 NINA-W15X-SW-5.0.0-001.bin                    # signature file next to the image
python xmodem.py --signature NINA-W15X-SI-5.0.0-001.txt COM22 NINA-W15X-SW-5.0.0-001.bin
```

**ODIN-W2** (System Integration Manual UBX-14040040, section 2.1). The image
is the application binary that is linked at 0x08010000. The bootloader and the
stored settings are not changed. Rescue mode is entered by grounding
`SWITCH_0` and `SWITCH_1` during reset, and also when the bootloader finds no
valid application, for example after an interrupted transfer. There the tool
sends `r <baud in hex>`, `x 0x8010000`, the image and `q`. Both modes have been
run on an EVK-ODIN-W262: 1.7 MB in 422 s at 115200 baud and in 258 s through
rescue mode at 921600 baud, with the FTDI latency timer at its default of
16 ms.

**NINA-W13 / NINA-W15** (System Integration Manual UBX-17005730, section 2.4).
The image is signed. The tool takes the size from the image, the name from its
file name and the signature from the `-SI-` text file of the software package,
which it looks for next to the image (`NINA-W15X-SW-x.y.z-nnn.bin` has
`NINA-W15X-SI-x.y.z-nnn.txt`) unless `--signature` is given. The image id is 0.
This profile is covered by `test_xmodem.py` against a simulated module only.

There are more first generation modules (NINA-B1, NINA-B2, NINA-B3, NINA-B4,
ANNA-B1, ANNA-B4). They are added with an entry in `MODULE_PROFILES` after
checking their system integration manual: several of them also use the signed
`AT+UFWUPD`, but the packet size, baud rates and extra images (SoftDevice)
differ.

---

## Versioning policy

The tool version tracks the latest u-connectXpress **release** it has been
validated against. Three places must stay in lock-step:

| Where | What |
|-------|------|
| [`VERSION`](VERSION) | Source of truth, plain-text version string |
| [`xmodem.c`](xmodem.c) | `#define UCX_XMODEM_VERSION "X.Y.Z"` |
| [`xmodem.py`](xmodem.py) | `__version__ = "X.Y.Z"` |

The companion repo [u-blox/u-connectXpress](https://github.com/u-blox/u-connectXpress)
generator runs a sync check on every build and warns if these drift.

Releases are tagged on the form `X.Y.Z` (annotated tag, no `v` prefix), e.g.
`3.6.0`. Check it out with:

```bash
git clone --branch 3.6.0 https://github.com/u-blox/ucx-xmodem.git
```

---

## Troubleshooting

### "Module not responding to AT commands"
- Wrong COM port — list available ports with `Get-PnpDevice -Class Ports`
  (Windows) or `ls /dev/tty*` (Linux/macOS).
- Module is held in reset by another tool (e.g. an open serial-monitor in
  another program). Close the other tool.
- Wrong baud — tool always opens the AT phase at **115200**. If you have
  changed the persistent UART baud with `AT+UMRS`, set it back to 115200
  first.
- The module does not run u-connectXpress. Reset it with `SWITCH_1` and
  `SWITCH_2` pressed and use `--bootloader`.

### "No bootloader prompt"
- The bootloader restarts the module after 10 seconds without a command.
  Start the tool directly after the reset with `SWITCH_1` and `SWITCH_2`
  pressed.
- USB-to-UART driver issue — try unplugging/replugging the EVK.

### "Receiver ready (CRC mode)" never appears / `Probe 1: \x15\x15\x15`
- The module is **already in XMODEM mode** from a previous interrupted
  attempt. Power-cycle the EVK (or wait ~60 s for the bootloader timeout)
  and try again.

### `+STARTUP` appears mid-transfer / NAK on block 2
- You are running an old (pre-3.4.0) version of the tool that slept after
  block 1. Pull the latest `main` (or check out tag `3.4.0`).

### "Block N failed after 10 retries"
- Cable quality / USB hub — try a shorter, known-good USB cable, plug
  directly into the host (no hub).
- Baud rate too high for the cable/driver combination — drop from
  `1000000` to `460800` or back to `115200`.
- Run again with `--debug` and attach the log to your support ticket.

### "Transfer cancelled by receiver" (CAN, 0x18)
- Image rejected by the bootloader (wrong product, wrong signing, corrupt
  binary). Verify the `.bin` is the correct one for your module.

### Python: `ModuleNotFoundError: No module named 'serial'`
- Install pyserial in the **same** Python interpreter you run `xmodem.py`
  with:
  ```bash
  python -m pip install pyserial
  ```
- Note: `python xmodem.py --version` works **without** pyserial — the import
  is lazy.

### Windows: `Could not open serial port COMxx`, error 5
- Permission / sharing violation — another program (Tera Term, PuTTY,
  Arduino IDE, VS Code serial monitor) has the port open. Close it.

### Windows: `Could not open serial port COMxx`, error 2
- Port does not exist. Re-check `Get-PnpDevice -Class Ports`.

---

## Limitations and known issues

- Only the **C/Win32** implementation builds out of the box on Windows.
  Porting to POSIX `termios` is straightforward — patches welcome.
- No simultaneous transfer to multiple modules from the same process.
- The post-flash `AT+GMR` version-check loop is best-effort (fail-soft) —
  a missing version readout does **not** indicate a failed flash. The
  authoritative success indicator is `[XMODEM] Transfer completed
  successfully` followed by `Firmware update completed successfully!`.
- No resume / partial-update support. A failed transfer must restart from
  block 1.
- The first generation modules (`--module`) are in the Python implementation
  only. NINA-W13 / NINA-W15 is not validated on hardware, and their bootloader
  prompt (`--bootloader`) is not supported.
- With 128-byte packets the transfer time is dominated by the latency timer of
  FTDI adapters (16 ms by default, per packet). The Python tool sets low
  latency on Linux and prints how to change it on Windows.
- The C implementation hard-codes the AT-mode baud at 115200 (the
  bootloader's expected default). If your module's persistent UART baud has
  been changed, restore it with `AT+UMRS` before flashing.

---

## Repository layout

```
ucx-xmodem/
├── README.md                 ← you are here
├── README_xmodem_python.md   ← deeper Python notes
├── README_xmodem_c.md        ← deeper C notes
├── VERSION                   ← single source of truth for the version
├── xmodem.c                  ← C/Win32 sender
├── xmodem.py                 ← Python sender
└── .gitignore
```

---

## Contributing / reporting issues

- Bug reports and pull requests: <https://github.com/u-blox/ucx-xmodem/issues>
- For protocol issues, please attach a log captured with `--debug` and
  include:
  - Module part number and firmware version (`AT+GMR`)
  - Host OS, USB-to-UART bridge, and baud rate used
  - Full command line you ran
  - Whether the module had been flashed before in the same session

When changing the protocol code, please update **both** `xmodem.py` and
`xmodem.c` so they stay byte-for-byte compatible at the wire level and
line-for-line aligned in user-visible output.

---

## See also

- [u-blox/u-connectXpress](https://github.com/u-blox/u-connectXpress) —
  u-connectXpress AT command specification, error codes, and the per-product
  user guides that document the `AT+USYFWUS` command.
- [u-blox short-range modules](https://www.u-blox.com/en/short-range-modules)
- [pyserial documentation](https://pyserial.readthedocs.io/)
- [XMODEM-1K protocol reference](https://en.wikipedia.org/wiki/XMODEM)
