#!/usr/bin/env python3
"""Tests of xmodem.py against a simulated bootloader command line interface.

Run with: python -m unittest test_xmodem

The simulated bootloader follows the receiver rules of
https://github.com/u-blox/u-connectClient/blob/master/docs/WINDOWED_XMODEM.md
"""

import os
import shutil
import struct
import tempfile
import unittest
from unittest import mock

import xmodem

STX, EOT, ACK, NAK, CAN = 0x02, 0x04, 0x06, 0x15, 0x18
DATA_SIZE = 1024
FRAME_SIZE = DATA_SIZE + 5


class FakeClock:
    """time.monotonic() and time.sleep() that only advance when the sender waits."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeBootloader:
    """A serial port with the bootloader CLI and its XMODEM receivers behind it."""

    def __init__(self, clock, window=3):
        self.clock = clock
        self.window = window  # 0: no 'w' command
        self.timeout = None
        self.rx = bytearray()  # Bytes for the host
        self.tx = bytearray()  # Bytes from the host that are not handled yet
        self.mode = "cli"
        self.expected = 1  # Next frame number, not wrapped
        self.nak_sent = False
        self.received = bytearray()
        self.frames_written = 0
        self.corrupt_frame = 0  # Answered once as if its CRC was bad
        self.lose_ack_of_frame = 0  # Its ACK is lost once
        self.always_nak = False
        self.cancel_at_frame = 0
        self.reject_image = False
        self.quit = False
        self.baudrate = 115200  # Of the host
        self.device_baudrate = 115200
        self.commands = []

    # pyserial interface used by XModemSender
    def read(self, size=1):
        if not self.rx:
            self.clock.sleep(self.timeout or 1)
            return b""
        data = bytes(self.rx[:size])
        del self.rx[:size]
        return data

    def write(self, data):
        if self.baudrate != self.device_baudrate:
            return len(data)  # Framing errors only
        self.tx += data
        self._run()
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        # The host may drop the 'C' of the plain transfer; it is sent every 0.5 s
        if self.mode == "plain" and self.expected == 1:
            self.rx[:] = b"C"
        else:
            self.rx.clear()

    def reset_output_buffer(self):
        pass

    def close(self):
        pass

    # The bootloader
    def _numbered(self, code, frame):
        self.rx += bytes([code, frame & 0xFF, (frame & 0xFF) ^ 0xFF])

    def _run(self):
        while self.tx:
            if self.mode == "cli":
                if b"\r" not in self.tx:
                    return
                line, _, rest = bytes(self.tx).partition(b"\r")
                self.tx[:] = rest
                self._command(line)
            elif self.tx[0] == EOT:
                del self.tx[:1]
                self._end_of_transfer()
            elif self.tx[0] == CAN:
                self.tx.clear()
                self.mode = "cli"
            elif len(self.tx) < FRAME_SIZE:
                return
            else:
                frame = bytes(self.tx[:FRAME_SIZE])
                del self.tx[:FRAME_SIZE]
                self._frame(frame)

    def _command(self, line):
        self.rx += line + b"\r\n"
        self.commands.append(line)
        if line == b"":
            self.rx += b"> "
        elif line.startswith(b"r "):
            self.device_baudrate = int(line[2:])
        elif line == b"w" and self.window:
            self.rx += f"W{self.window}\r\nC".encode()
            self.mode = "windowed"
        elif line == b"x":
            self.rx += b"C"
            self.mode = "plain"
        elif line == b"q":
            self.quit = True
        else:
            self.rx += b"ERROR\r\n> "

    def _frame(self, frame):
        assert frame[0] == STX and frame[1] ^ frame[2] == 0xFF
        number = frame[1]
        data = frame[3:3 + DATA_SIZE]
        assert struct.unpack(">H", frame[-2:])[0] == xmodem.XModemSender._calculate_crc16(None, data)
        self.frames_written += 1

        if self.cancel_at_frame and self.frames_written == self.cancel_at_frame:
            self.rx += bytes([CAN])
            self.mode = "cli"
            return
        bad = self.always_nak
        if number == self.corrupt_frame & 0xFF and self.expected == self.corrupt_frame:
            self.corrupt_frame = 0
            bad = True

        if self.mode == "plain":
            if bad:
                self.rx += bytes([NAK])
            else:
                if number == self.expected & 0xFF:
                    self.received += data
                    self.expected += 1
                self.rx += bytes([ACK])
            return

        if not bad and number == self.expected & 0xFF:
            self.received += data
            self.nak_sent = False
            if self.expected == self.lose_ack_of_frame:
                self.lose_ack_of_frame = 0
            else:
                self._numbered(ACK, self.expected)
            self.expected += 1
        elif not bad and (self.expected - 1 - number) & 0xFF < 127:
            # Resent because its ACK was lost
            self._numbered(ACK, self.expected - 1)
        elif not self.nak_sent or (bad and number == self.expected & 0xFF):
            # Only one NAK: the frames already on their way are dropped silently
            self._numbered(NAK, self.expected)
            self.nak_sent = True

    def _end_of_transfer(self):
        if self.mode == "plain":
            self.rx += bytes([ACK])
        else:
            self._numbered(ACK, self.expected)
        self.rx += b"ERROR\r\n> " if self.reject_image else b"OK\r\n> "
        self.mode = "cli"


class WindowedXmodemTest(unittest.TestCase):
    FRAME_COUNT = 10

    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch.multiple(xmodem.time, monotonic=self.clock.monotonic, sleep=self.clock.sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bootloader = FakeBootloader(self.clock)

    def send(self, frame_count=None):
        frame_count = frame_count or self.FRAME_COUNT
        self.image = bytes((i * 7 + i // 251) & 0xFF for i in range(frame_count * DATA_SIZE - 100))
        handle, path = tempfile.mkstemp(suffix=".bin")
        self.addCleanup(os.remove, path)
        with os.fdopen(handle, "wb") as f:
            f.write(self.image)
        sender = xmodem.XModemSender.__new__(xmodem.XModemSender)
        sender.serial = self.bootloader
        sender.debug = False
        with mock.patch("builtins.print"):
            return sender.send_file_cli(path)

    def assert_image_received(self, frame_count=None):
        frame_count = frame_count or self.FRAME_COUNT
        received = bytes(self.bootloader.received)
        self.assertEqual(frame_count * DATA_SIZE, len(received))
        self.assertEqual(self.image, received[:len(self.image)])
        self.assertEqual(b"\x1A" * 100, received[len(self.image):])
        self.assertTrue(self.bootloader.quit)

    def test_bootloader_with_window_gets_the_image_windowed(self):
        self.assertTrue(self.send())
        self.assert_image_received()
        self.assertEqual(self.FRAME_COUNT, self.bootloader.frames_written)

    def test_frame_numbers_wrap_after_255(self):
        self.bootloader.window = 127
        self.bootloader.corrupt_frame = 300
        self.assertTrue(self.send(600))
        self.assert_image_received(600)

    def test_bad_frame_is_resent_from_the_nak(self):
        self.bootloader.corrupt_frame = 5
        self.assertTrue(self.send())
        self.assert_image_received()
        self.assertGreater(self.bootloader.frames_written, self.FRAME_COUNT)

    def test_last_frame_is_resent_when_its_ack_is_lost(self):
        self.bootloader.lose_ack_of_frame = self.FRAME_COUNT
        self.assertTrue(self.send())
        self.assert_image_received()
        self.assertEqual(self.FRAME_COUNT + 1, self.bootloader.frames_written)

    def test_bootloader_without_window_gets_plain_xmodem(self):
        self.bootloader.window = 0
        self.assertTrue(self.send())
        self.assert_image_received()

    def test_transfer_is_cancelled_when_every_frame_is_naked(self):
        self.bootloader.always_nak = True
        self.assertFalse(self.send())
        self.assertFalse(self.bootloader.quit)
        self.assertEqual("cli", self.bootloader.mode)  # CAN CAN CAN was sent

    def test_transfer_fails_when_the_bootloader_cancels(self):
        self.bootloader.cancel_at_frame = 4
        self.assertFalse(self.send())
        self.assertFalse(self.bootloader.quit)

    def test_module_is_not_restarted_when_the_image_is_rejected(self):
        self.bootloader.reject_image = True
        self.assertFalse(self.send())
        self.assertFalse(self.bootloader.quit)

    # The module is already in the bootloader CLI (SWITCH_1 and SWITCH_2)
    def update(self, **options):
        self.image = bytes(i & 0xFF for i in range(self.FRAME_COUNT * DATA_SIZE - 100))
        handle, path = tempfile.mkstemp(suffix=".bin")
        self.addCleanup(os.remove, path)
        with os.fdopen(handle, "wb") as f:
            f.write(self.image)
        serial = mock.Mock()
        serial.Serial.return_value = self.bootloader
        with mock.patch.object(xmodem, "serial", serial), mock.patch("builtins.print"):
            return xmodem.ublox_firmware_update("COM3", path, **options)

    def commands(self):
        """The commands up to the restart; the version check follows it."""
        commands = self.bootloader.commands
        return commands[:commands.index(b"q") + 1]

    def test_option_sends_plain_xmodem_and_no_at_command(self):
        self.assertTrue(self.update(bootloader=True))
        self.assert_image_received()
        self.assertEqual([b"", b"x", b"q"], self.commands())

    def test_prompt_is_detected_when_at_is_answered_by_the_bootloader(self):
        self.assertTrue(self.update())
        self.assert_image_received()
        self.assertEqual([b"AT", b"", b"x", b"q"], self.commands())

    def test_baud_rate_is_changed_before_the_transfer(self):
        self.assertTrue(self.update(baudrate=921600, bootloader=True))
        self.assert_image_received()
        self.assertEqual([b"", b"r 921600", b"", b"x", b"q"], self.commands())
        self.assertEqual(921600, self.bootloader.baudrate)

    def test_windowed_transfer_from_the_prompt(self):
        self.assertTrue(self.update(bootloader=True, windowed=True))
        self.assert_image_received()
        self.assertEqual([b"", b"w", b"q"], self.commands())

    def test_update_fails_without_a_prompt(self):
        self.bootloader.device_baudrate = 9600
        self.assertFalse(self.update(bootloader=True))
        self.assertEqual(b"", bytes(self.bootloader.received))


class FakeOdinW2:
    """A serial port with an ODIN-W2 behind it: application, bootloader prompt and XMODEM receiver.

    The bootloader takes XMODEM-CRC16 with 128-byte packets. AT+UFWUPD restarts
    the module into the receiver without an OK. In rescue mode the baud rate is
    given in hex and the transfer is started with 'x <address>'.
    """

    SOH = 0x01
    DATA_SIZE = 128
    FRAME_SIZE = DATA_SIZE + 5

    def __init__(self, clock, mode="app"):
        self.clock = clock
        self.mode = mode  # app, cli or xmodem
        self.timeout = None
        self.rx = bytearray()
        self.tx = bytearray()
        self.expected = 1
        self.received = bytearray()
        self.commands = []
        self.quit = False
        self.baudrate = 115200  # Of the host
        self.device_baudrate = 115200
        self.address = None
        self.model = b"ODIN-W2"  # Answer to AT+GMM, b"" for ERROR
        self.type_code = b"ODIN-W262-04B-00"  # Answer to ATI0
        self.signed = False  # AT+UFWUPD needs id, size, signature, name and flags
        self.ufwupd = None

    def read(self, size=1):
        if not self.rx:
            self.clock.sleep(self.timeout or 1)
            return b""
        data = bytes(self.rx[:size])
        del self.rx[:size]
        return data

    def write(self, data):
        if self.baudrate != self.device_baudrate:
            return len(data)  # Framing errors only
        self.tx += data
        self._run()
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        # The 'C' is sent repeatedly until the first packet
        if self.mode == "xmodem" and self.expected == 1 and self.baudrate == self.device_baudrate:
            self.rx[:] = b"C"
        else:
            self.rx.clear()

    def reset_output_buffer(self):
        pass

    def close(self):
        pass

    def _run(self):
        while self.tx:
            if self.mode == "xmodem":
                if self.tx[0] == EOT:
                    del self.tx[:1]
                    self.rx += bytes([ACK])
                    self.mode = "cli" if self.address is not None else "app"
                elif self.tx[0] == STX:
                    self.tx.clear()
                    self.rx += bytes([CAN])  # 1K packets are not supported
                elif len(self.tx) < self.FRAME_SIZE:
                    return
                else:
                    frame = bytes(self.tx[:self.FRAME_SIZE])
                    del self.tx[:self.FRAME_SIZE]
                    self._frame(frame)
                continue
            if b"\r" not in self.tx:
                return
            line, _, rest = bytes(self.tx).partition(b"\r")
            self.tx[:] = rest
            self.commands.append(line)
            if self.mode == "app":
                self._at_command(line)
            else:
                self._cli_command(line)

    def _at_command(self, line):
        if line == b"AT":
            self.rx += b"AT\r\nOK\r\n"
        elif line == b"AT+GMM" and self.model:
            self.rx += b"AT+GMM\r\r\n\"" + self.model + b"\"\r\nOK\r\n"
        elif line == b"ATI0":
            self.rx += b"ATI0\r\r\n\"" + self.type_code + b"\"\r\nOK\r\n"
        elif line == b"AT+GMR":
            self.rx += b"AT+GMR\r\n\"9.0.0\"\r\nOK\r\n"
        elif line.startswith(b"AT+UFWUPD=0,"):
            # Restart into the bootloader at the given baud rate, no OK
            self.ufwupd = line.split(b",")
            if self.signed and len(self.ufwupd) != 7:
                self.rx += b"ERROR\r\n"
                return
            self.device_baudrate = int(self.ufwupd[1])
            self.mode = "xmodem"
        else:
            self.rx += b"ERROR\r\n"

    def _cli_command(self, line):
        if line == b"":
            self.rx += b"\r\n>"
        elif line.startswith(b"r "):
            self.device_baudrate = int(line[2:], 16)
        elif line.startswith(b"x "):
            self.address = int(line[2:], 16)
            self.rx += b"C"
            self.mode = "xmodem"
        elif line == b"q":
            self.quit = True
            self.mode = "app"
            self.device_baudrate = 115200
        else:
            self.rx += b"\r\nERROR\r\n>"

    def _frame(self, frame):
        assert frame[0] == self.SOH and frame[1] ^ frame[2] == 0xFF
        data = frame[3:3 + self.DATA_SIZE]
        assert struct.unpack(">H", frame[-2:])[0] == xmodem.XModemSender._calculate_crc16(None, data)
        if frame[1] == self.expected & 0xFF:
            self.received += data
            self.expected += 1
        self.rx += bytes([ACK])


class OdinW2Test(unittest.TestCase):
    IMAGE_SIZE = 300 * 128 - 50  # More than 255 packets: the packet number wraps

    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch.multiple(xmodem.time, monotonic=self.clock.monotonic, sleep=self.clock.sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def update(self, device, name="ODIN-W26X.bin", **options):
        self.module = device
        self.image = bytes((i * 5 + i // 253) & 0xFF for i in range(self.IMAGE_SIZE))
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        self.path = os.path.join(directory, name)
        with open(self.path, "wb") as f:
            f.write(self.image)
        serial = mock.Mock()
        serial.Serial.return_value = device
        with mock.patch.object(xmodem, "serial", serial), mock.patch("builtins.print"):
            return xmodem.ublox_firmware_update("COM3", self.path, **options)

    def assert_image_received(self):
        received = bytes(self.module.received)
        self.assertEqual(300 * 128, len(received))
        self.assertEqual(self.image, received[:len(self.image)])
        self.assertEqual(b"\x1A" * 50, received[len(self.image):])

    def test_application_is_updated_with_ufwupd_and_128_byte_packets(self):
        self.assertTrue(self.update(FakeOdinW2(self.clock)))
        self.assert_image_received()
        self.assertEqual([b"AT", b"AT+GMM", b"AT+UFWUPD=0,115200"], self.module.commands[:3])

    def test_module_is_detected_with_ati0_when_gmm_is_not_answered(self):
        module = FakeOdinW2(self.clock)
        module.model = b""
        self.assertTrue(self.update(module))
        self.assert_image_received()
        self.assertEqual([b"AT", b"AT+GMM", b"ATI0", b"AT+UFWUPD=0,115200"], self.module.commands[:4])

    def test_baud_rate_is_given_to_ufwupd(self):
        self.assertTrue(self.update(FakeOdinW2(self.clock), baudrate=921600, module="odin-w2"))
        self.assert_image_received()
        self.assertEqual(b"AT+UFWUPD=0,921600", self.module.commands[1])

    def test_unknown_model_gets_the_u_connectxpress_procedure(self):
        module = FakeOdinW2(self.clock)
        module.model = b"NORA-W36"
        self.update(module)
        self.assertIn(b"AT+USYFWUS=115200", self.module.commands)
        self.assertNotIn(b"AT+UFWUPD=0,115200", self.module.commands)

    def test_signed_module_gets_size_signature_and_name(self):
        module = FakeOdinW2(self.clock)
        module.model = b"NINA-W15"
        module.signed = True
        signature = "Z2f8x9cJbR1vMWkqg5o33KaIX1KwWe9L31y1Mw55ubtvXLcGwfN/RlSIA\neaGZNfnQumLqKckY6+A==\n"
        self.addCleanup(lambda: None)
        with tempfile.TemporaryDirectory() as directory:
            signature_file = os.path.join(directory, "NINA-W15X-SI-4.0.0-006.txt")
            with open(signature_file, "w") as f:
                f.write(signature)
            self.assertTrue(self.update(module, name="NINA-W15X-SW-4.0.0-006.bin", signature_file=signature_file))
        self.assert_image_received()
        self.assertEqual([b"AT+UFWUPD=0", b"115200", b"0", str(self.IMAGE_SIZE).encode(),
                          signature.replace("\n", "").encode(), b"NINA-W15X-SW-4.0.0-006", b"rwx"],
                         self.module.ufwupd)

    def test_signature_file_next_to_the_image_is_used(self):
        self.assertEqual(None, xmodem.read_signature(os.path.join("nowhere", "NINA-W15X-SW-4.0.0-006.bin")))
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "NINA-W15X-SI-4.0.0-006.txt"), "w") as f:
                f.write("abc\r\ndef==\r\n")
            self.assertEqual("abcdef==", xmodem.read_signature(os.path.join(directory, "NINA-W15X-SW-4.0.0-006.bin")))

    def test_signed_module_is_not_updated_without_a_signature(self):
        module = FakeOdinW2(self.clock)
        module.model = b"NINA-W15"
        module.signed = True
        self.assertFalse(self.update(module, name="NINA-W15X-SW-4.0.0-006.bin"))
        self.assertEqual([b"AT", b"AT+GMM"], self.module.commands)
        self.assertFalse(self.update(module, module="nina-w15", bootloader=True))

    def test_rescue_mode_uses_hex_baud_rate_and_the_application_address(self):
        self.assertTrue(self.update(FakeOdinW2(self.clock, mode="cli"), baudrate=921600, bootloader=True,
                                    module="odin-w2"))
        self.assert_image_received()
        commands = self.module.commands
        self.assertEqual([b"", b"r E1000", b"", b"x 0x8010000", b"q"], commands[:commands.index(b"q") + 1])
        self.assertEqual(0x08010000, self.module.address)
        self.assertTrue(self.module.quit)

    def test_rescue_mode_is_detected_when_at_is_answered_by_the_prompt(self):
        self.assertTrue(self.update(FakeOdinW2(self.clock, mode="cli"), module="odin-w2"))
        self.assert_image_received()
        self.assertIn(b"x 0x8010000", self.module.commands)
        self.assertNotIn(b"AT+UFWUPD=0,115200", self.module.commands)

    def test_unsupported_baud_rate_and_windowed_are_rejected(self):
        self.assertFalse(self.update(FakeOdinW2(self.clock), baudrate=1000000))
        self.assertFalse(self.update(FakeOdinW2(self.clock), windowed=True))
        self.assertEqual([b"AT", b"AT+GMM"], self.module.commands)
        self.assertFalse(self.update(FakeOdinW2(self.clock), module="nina-b1"))
        self.assertEqual([], self.module.commands)

    def test_other_modules_still_get_1k_packets(self):
        module = FakeOdinW2(self.clock, mode="xmodem")
        sender = xmodem.XModemSender.__new__(xmodem.XModemSender)
        sender.serial = module
        sender.debug = False
        handle, path = tempfile.mkstemp(suffix=".bin")
        self.addCleanup(os.remove, path)
        with os.fdopen(handle, "wb") as f:
            f.write(b"x" * 2000)
        with mock.patch("builtins.print"):
            self.assertFalse(sender.send_file(path, close=False))  # The ODIN-W2 receiver cancels STX packets


if __name__ == "__main__":
    unittest.main()
