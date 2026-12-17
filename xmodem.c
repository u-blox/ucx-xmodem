/**
 * @file xmodem.c
 * @brief XMODEM Sender for u-blox Module Firmware Updates
 *
 * Simple XMODEM-1K sender tested with real u-blox hardware.
 * Includes robust error handling and buffer management.
 *
 * Compilation:
 *   GCC/MinGW:  gcc -o xmodem xmodem.c -lkernel32
 *   Visual Studio: cl /Fe:xmodem.exe xmodem.c kernel32.lib
 *
 * Usage: xmodem.exe COM3 firmware.bin [115200]
 *        xmodem.exe --windowed COM3 firmware.bin [921600]
 *        xmodem.exe --bootloader COM3 firmware.bin [921600]
 *
 * --windowed uses the windowed XMODEM-1K transfer of the bootloader command
 * line ('w' command, entered with AT+USYBL), which does not wait for the ACK
 * of each frame, and plain XMODEM-1K ('x') if the bootloader does not support
 * it. See
 * https://github.com/u-blox/u-connectClient/blob/master/docs/WINDOWED_XMODEM.md
 *
 * --bootloader is for a module that is already at the '>' prompt of the
 * bootloader command line, entered with SWITCH_1 and SWITCH_2 pressed during
 * reset. No AT command is sent, so it does not need u-connectXpress to run on
 * the module. The prompt is also detected without the option when the module
 * answers AT with it.
 */

/* Tool version. Kept in sync with the u-connectXpress user guide and the
 * latest u-blox module firmware release that this tool has been validated
 * against. */
#define UCX_XMODEM_VERSION "3.6.0"

#include <windows.h>
#include <stdio.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <stdlib.h>

// XMODEM Protocol Constants
#define SOH 0x01         // Start of Header (128-byte blocks)
#define STX 0x02         // Start of Text (1K blocks)
#define EOT 0x04         // End of Transmission
#define ACK 0x06         // Acknowledge
#define NAK 0x15         // Negative Acknowledge
#define CAN 0x18         // Cancel
#define SUB 0x1A         // Padding character
#define C_CHAR 0x43      // Request CRC mode ('C')

#define BLOCK_SIZE 1024
#define MAX_RETRIES 10
#define TIMEOUT_MS 3000

// Windowed XMODEM through the bootloader command line interface (CLI)
#define MAX_WINDOW 127              // The receiver tells frames up to 127 behind from new ones
#define FIRST_TIMEOUT_MS 30000      // First frame and EOT: flash erase, image check
#define EOT_TRIES 3
#define CLI_TIMEOUT_MS 3000
#define CLI_FINISH_TIMEOUT_MS 30000

// Verbose debug logging (enabled with --debug / -d). Off by default to keep
// normal output clean; on, prints per-block byte-level activity for
// customer/field troubleshooting.
static bool g_debug = false;
#define DBG(...) do { if (g_debug) { printf("[DBG] " __VA_ARGS__); } } while (0)

static uint16_t calculate_crc16(const uint8_t* data, size_t length) {
    uint16_t crc = 0x0000;
    for (size_t i = 0; i < length; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int j = 0; j < 8; j++) {
            crc = (crc & 0x8000) ? (crc << 1) ^ 0x1021 : (crc << 1);
        }
    }
    return crc;
}

static bool serial_write(HANDLE hSerial, const uint8_t* data, size_t length) {
    DWORD bytesWritten;
    if (!WriteFile(hSerial, data, (DWORD)length, &bytesWritten, NULL)) {
        return false;
    }
    FlushFileBuffers(hSerial);
    return bytesWritten == length;
}

static bool serial_read_byte(HANDLE hSerial, uint8_t* byte, DWORD timeout_ms) {
    COMMTIMEOUTS timeouts = {0};
    timeouts.ReadIntervalTimeout = timeout_ms;
    timeouts.ReadTotalTimeoutConstant = timeout_ms;
    SetCommTimeouts(hSerial, &timeouts);
    
    DWORD bytesRead;
    return ReadFile(hSerial, byte, 1, &bytesRead, NULL) && bytesRead == 1;
}

static void serial_flush_input(HANDLE hSerial) {
    PurgeComm(hSerial, PURGE_RXCLEAR);
}

static char* format_port_name(const char* port_name) {
    static char formatted_name[256];
    
    // Check if already formatted or if it's a low COM port
    if (strncmp(port_name, "\\\\.\\", 4) == 0) {
        strcpy_s(formatted_name, sizeof(formatted_name), port_name);
        return formatted_name;
    }
    
    // For COM ports 1-9, use simple format
    if (strlen(port_name) == 4 && strncmp(port_name, "COM", 3) == 0 && 
        port_name[3] >= '1' && port_name[3] <= '9') {
        strcpy_s(formatted_name, sizeof(formatted_name), port_name);
        return formatted_name;
    }
    
    // For COM10 and higher, use Windows extended format
    if (strncmp(port_name, "COM", 3) == 0) {
        snprintf(formatted_name, sizeof(formatted_name), "\\\\.\\%s", port_name);
        return formatted_name;
    }
    
    // For other formats, assume it's correct
    strcpy_s(formatted_name, sizeof(formatted_name), port_name);
    return formatted_name;
}

static bool wait_for_start_signal(HANDLE hSerial) {
    printf("Waiting for receiver ready signal...\n");
    serial_flush_input(hSerial);

    uint8_t byte;
    DWORD start_time = GetTickCount();

    while ((GetTickCount() - start_time) < 60000) {  // 60 second timeout
        if (serial_read_byte(hSerial, &byte, 1000)) {
            DBG("start-signal byte 0x%02X\n", byte);
            if (byte == C_CHAR) {
                printf("Receiver ready (CRC mode)\n");
                return true;
            } else if (byte == NAK) {
                printf("Receiver ready (checksum mode)\n");
                return true;
            } else if (byte == CAN) {
                printf("Transfer cancelled by receiver\n");
                return false;
            } else {
                printf("Unexpected response: 0x%02X\n", byte);
                Sleep(100);
                serial_flush_input(hSerial);
            }
        }
    }
    
    printf("Timeout waiting for start signal\n");
    return false;
}

static bool send_block(HANDLE hSerial, uint8_t block_num, const uint8_t* data) {
    uint8_t block[3 + BLOCK_SIZE + 2];     // Header + data + CRC
    uint8_t block_complement = ~block_num;  // Bitwise complement for XMODEM protocol
    
    // Build block: STX + block_num + complement + data + CRC16
    block[0] = STX;
    block[1] = block_num;
    block[2] = block_complement;
    memcpy(&block[3], data, BLOCK_SIZE);
    
    uint16_t crc = calculate_crc16(data, BLOCK_SIZE);
    block[3 + BLOCK_SIZE] = (crc >> 8) & 0xFF;
    block[4 + BLOCK_SIZE] = crc & 0xFF;
    
    // Send block with retries
    for (int retry = 0; retry < MAX_RETRIES; retry++) {
        if (retry > 0) {
            printf("\n[XMODEM] Retrying block %u (try %d/%d)\n", block_num, retry + 1, MAX_RETRIES);
        }
        DBG("send block %u (try %d), %u bytes, crc=0x%04X\n",
            block_num, retry + 1, (unsigned)sizeof(block), crc);

        // Pre-send flush for block 2: bootloader may still have garbage in buffer
        if (block_num == 2 && retry == 0) {
            serial_flush_input(hSerial);
        }

        if (!serial_write(hSerial, block, sizeof(block))) {
            printf("\n[XMODEM] Failed to write block %u\n", block_num);
            continue;
        }

        // Wait for response. Block 1 may take several seconds while the bootloader
        // erases flash; subsequent blocks are normally acknowledged within ~100 ms.
        DWORD wait_ms = (block_num == 1) ? 30000 : TIMEOUT_MS;
        uint8_t response;
        if (serial_read_byte(hSerial, &response, wait_ms)) {
            DBG("block %u response 0x%02X\n", block_num, response);
            if (response == ACK) {
                return true;
            } else if (response == NAK) {
                if (retry > 0) printf("[XMODEM] NAK received for block %u\n", block_num);
                Sleep(100);
                serial_flush_input(hSerial);
                continue;
            } else if (response == CAN) {
                printf("\n[XMODEM] Cancelled by receiver\n");
                return false;
            } else {
                printf("\n[XMODEM] Unexpected response 0x%02X for block %u", response, block_num);

                // Read and display any additional bytes in buffer for debugging
                uint8_t extra_byte;
                int extra_count = 0;
                printf(" - Additional bytes: ");
                while (serial_read_byte(hSerial, &extra_byte, 100) && extra_count < 10) {
                    printf("0x%02X ", extra_byte);
                    extra_count++;
                }
                printf("\n");

                Sleep(200);
                serial_flush_input(hSerial);
                continue;
            }
        } else {
            if (retry > 0) printf("[XMODEM] Timeout waiting for response on block %u\n", block_num);
            Sleep(100);
            serial_flush_input(hSerial);
        }
    }

    printf("\n[XMODEM] Failed after %d retries for block %u\n", MAX_RETRIES, block_num);
    return false;
}

static bool send_eot(HANDLE hSerial) {
    printf("[XMODEM] Sending EOT\n");
    
    for (int attempt = 0; attempt < MAX_RETRIES; attempt++) {
        uint8_t eot = EOT;
        if (!serial_write(hSerial, &eot, 1)) {
            printf("[XMODEM] Failed to send EOT\n");
            continue;
        }
        
        uint8_t response;
        if (serial_read_byte(hSerial, &response, TIMEOUT_MS)) {
            if (response == ACK) {
                printf("[XMODEM] Transfer completed successfully\n");
                return true;
            } else {
                printf("[XMODEM] Unexpected EOT response: 0x%02X\n", response);
            }
        } else {
            printf("[XMODEM] Timeout waiting for EOT response\n");
        }
        Sleep(1000);
    }
    
    printf("[XMODEM] Failed to get EOT acknowledgment\n");
    return false;
}

static bool xmodem_send_file(HANDLE hSerial, const char* filename) {
    FILE* file = fopen(filename, "rb");
    if (!file) {
        printf("Error: Could not open file '%s'\n", filename);
        return false;
    }
    
    // Get file size
    fseek(file, 0, SEEK_END);
    long file_size = ftell(file);
    fseek(file, 0, SEEK_SET);
    
    unsigned long total_blocks = (unsigned long)((file_size + BLOCK_SIZE - 1) / BLOCK_SIZE);
    
    printf("Sending file: %s\n", filename);
    printf("File size: %ld bytes\n", file_size);
    printf("Total blocks: %lu\n", total_blocks);
    printf("Protocol: XMODEM-1K with CRC-16\n");
    
    // Wait for receiver ready
    if (!wait_for_start_signal(hSerial)) {
        fclose(file);
        return false;
    }
    
    // Send all blocks
    uint8_t block_num = 1;
    uint8_t data_buffer[BLOCK_SIZE];
    
    for (unsigned long block_index = 0; block_index < total_blocks; block_index++) {
        // Read and pad block
        memset(data_buffer, SUB, BLOCK_SIZE);
        size_t bytes_read = fread(data_buffer, 1, BLOCK_SIZE, file);
        
        if (bytes_read == 0 && block_index < total_blocks - 1) {
            printf("Error: Unexpected end of file\n");
            fclose(file);
            return false;
        }
        
        // Send block
        if (!send_block(hSerial, block_num, data_buffer)) {
            printf("Error: Failed to send block %u\n", block_num);
            fclose(file);
            return false;
        }

        // NOTE: Do NOT sleep after block 1. The ACK for block 1 is only emitted
        // by the bootloader once the flash erase has completed and the block has
        // been written. Adding a delay here exceeds the bootloader's inter-block
        // timeout and causes it to NAK, then abort and reset the module.

        // In-place progress indicator. Print a newline once at completion.
        unsigned long pct = (block_index + 1) * 100 / total_blocks;
        printf("\rProgress: %3lu%% (%lu/%lu blocks)", pct, block_index + 1, total_blocks);
        fflush(stdout);
        if (block_index + 1 == total_blocks) {
            printf("\n");
        }

        // Increment block number with natural 8-bit wraparound
        block_num = (block_num + 1) % 256;
    }
    
    fclose(file);
    return send_eot(hSerial);
}

// Read the bootloader CLI until it sends `end`.
// Returns the window of a "W<n>" line before it, 0 without one, -1 on ERROR or a timeout.
static int cli_wait_for(HANDLE hSerial, const char* end, DWORD timeout_ms) {
    char line[16];
    size_t length = 0;
    size_t end_length = strlen(end);
    int window = 0;
    DWORD start_time = GetTickCount();

    line[0] = '\0';
    while ((GetTickCount() - start_time) < timeout_ms) {
        uint8_t byte;
        if (!serial_read_byte(hSerial, &byte, 100)) {
            continue;
        }
        if (byte == '\n') {
            if (line[0] == 'W') {
                window = atoi(&line[1]);
            }
            length = 0;
            line[0] = '\0';
            continue;
        }
        if (length == sizeof(line) - 1) {
            // Keep the end of a long line
            memmove(line, &line[1], --length);
        }
        line[length++] = (char)byte;
        line[length] = '\0';
        if (length >= end_length && strcmp(&line[length - end_length], end) == 0) {
            return window;
        }
        if (strstr(line, "ERROR") != NULL) {
            return -1;
        }
    }
    return -1;
}

static int cli_command(HANDLE hSerial, const char* command, const char* end, DWORD timeout_ms) {
    serial_write(hSerial, (const uint8_t*)command, strlen(command));
    return cli_wait_for(hSerial, end, timeout_ms);
}

// Read a reply of the windowed transfer: ACK or NAK with the frame number, CAN,
// or 0 on a timeout. Other bytes, like the 'C' sent before the first frame, are
// skipped. After a broken ACK or NAK a CAN may be its frame number, so it is skipped.
static int window_read_reply(HANDLE hSerial, uint8_t* number, DWORD timeout_ms) {
    uint8_t reply[3];
    size_t length = 0;
    int suspect = 0;
    DWORD start_time = GetTickCount();

    while ((GetTickCount() - start_time) < timeout_ms) {
        if (!serial_read_byte(hSerial, &reply[length], 50)) {
            continue;
        }
        length++;
        if (reply[0] == CAN && suspect == 0) {
            return CAN;
        }
        if (reply[0] != ACK && reply[0] != NAK) {
            length = 0;
            suspect = (suspect > 0) ? suspect - 1 : 0;
        } else if (length == 3) {
            if ((reply[1] ^ reply[2]) == 0xFF) {
                *number = reply[1];
                return reply[0];
            }
            reply[0] = reply[1];
            reply[1] = reply[2];
            length = 2;
            suspect = 2;
        }
    }
    return 0;
}

// Send frame number index + 1. Frames are rebuilt from the file when resent.
static bool window_send_frame(HANDLE hSerial, FILE* file, unsigned long index) {
    uint8_t frame[3 + BLOCK_SIZE + 2];
    uint8_t number = (uint8_t)(index + 1);

    memset(&frame[3], SUB, BLOCK_SIZE);
    if (fseek(file, (long)(index * BLOCK_SIZE), SEEK_SET) != 0 ||
        fread(&frame[3], 1, BLOCK_SIZE, file) == 0) {
        printf("\nError: Could not read block %lu of the file\n", index + 1);
        return false;
    }
    uint16_t crc = calculate_crc16(&frame[3], BLOCK_SIZE);
    frame[0] = STX;
    frame[1] = number;
    frame[2] = (uint8_t)~number;
    frame[3 + BLOCK_SIZE] = (crc >> 8) & 0xFF;
    frame[4 + BLOCK_SIZE] = crc & 0xFF;

    // No FlushFileBuffers(): the next frames follow without waiting for this one
    DWORD bytesWritten;
    return WriteFile(hSerial, frame, sizeof(frame), &bytesWritten, NULL) &&
           bytesWritten == sizeof(frame);
}

// Send the file with up to `window` frames unacknowledged.
static bool xmodem_send_windowed(HANDLE hSerial, const char* filename, unsigned long window) {
    FILE* file = fopen(filename, "rb");
    if (!file) {
        printf("Error: Could not open file '%s'\n", filename);
        return false;
    }
    fseek(file, 0, SEEK_END);
    long file_size = ftell(file);
    unsigned long count = (unsigned long)((file_size + BLOCK_SIZE - 1) / BLOCK_SIZE);
    if (count == 0) {
        printf("Error: The file is empty\n");
        fclose(file);
        return false;
    }

    printf("Sending file: %s\n", filename);
    printf("File size: %ld bytes\n", file_size);
    printf("Total blocks: %lu\n", count);
    printf("Protocol: Windowed XMODEM-1K with CRC-16, window %lu\n", window);

    // Frame indexes: base is the oldest unacknowledged one, sent the next to send
    unsigned long base = 0;
    unsigned long sent = 0;
    int errors = 0;
    uint8_t number = 0;

    while (base < count) {
        // The first frame is sent alone: it selects the slot, which may be erased first
        unsigned long limit = (base == 0) ? 1 : window;
        while (sent < count && sent - base < limit) {
            if (!window_send_frame(hSerial, file, sent)) {
                fclose(file);
                return false;
            }
            sent++;
        }

        int reply = window_read_reply(hSerial, &number, (base == 0) ? FIRST_TIMEOUT_MS : TIMEOUT_MS);
        DBG("reply 0x%02X frame %u, base %lu, next %lu\n", reply, number, base + 1, sent + 1);
        if (reply == CAN) {
            printf("\n[XMODEM] Cancelled by receiver\n");
            fclose(file);
            return false;
        }
        // Frame n is the one at index n - 1, counted from base modulo 256
        unsigned long ahead = (uint8_t)(number - (uint8_t)(base + 1));
        if (reply == ACK) {
            if (ahead < sent - base) {
                base += ahead + 1;
                errors = 0;
                printf("\rProgress: %3lu%% (%lu/%lu blocks)", base * 100 / count, base, count);
                fflush(stdout);
            }
            continue;  // Other ACKs are replies to resent frames
        }
        if (reply == NAK) {
            if (ahead > sent - base) {
                continue;
            }
            if (ahead > 0) {
                // A NAK also tells that the frames before it are received
                base += ahead;
                errors = 0;
            }
        }
        if (++errors >= MAX_RETRIES) {
            static const uint8_t cancel[] = {CAN, CAN, CAN};
            serial_write(hSerial, cancel, sizeof(cancel));
            printf("\n[XMODEM] Too many errors at block %lu\n", base + 1);
            fclose(file);
            return false;
        }
        DBG("resending from block %lu\n", base + 1);
        sent = base;
    }
    fclose(file);
    printf("\n");

    // EOT is acknowledged with the number after the last frame
    for (int attempt = 0; attempt < EOT_TRIES; attempt++) {
        uint8_t eot = EOT;
        serial_write(hSerial, &eot, 1);
        int reply;
        while ((reply = window_read_reply(hSerial, &number, FIRST_TIMEOUT_MS)) != 0) {
            if (reply == CAN) {
                printf("[XMODEM] Cancelled by receiver\n");
                return false;
            }
            if (reply == ACK && number == (uint8_t)(count + 1)) {
                printf("[XMODEM] Transfer completed successfully\n");
                return true;
            }
        }
    }
    printf("[XMODEM] Failed to get EOT acknowledgment\n");
    return false;
}

// Send CR until the bootloader CLI answers with its prompt.
static bool cli_prompt(HANDLE hSerial) {
    // The first CR may hit a stray byte and give ERROR before the prompt
    return cli_command(hSerial, "\r", "> ", CLI_TIMEOUT_MS) >= 0 ||
           cli_command(hSerial, "\r", "> ", CLI_TIMEOUT_MS) >= 0;
}

// Change the baud rate in-place (no close/reopen to avoid DTR/RTS toggle resetting the module)
static bool set_baud_rate(HANDLE hSerial, DWORD baud_rate) {
    DCB dcb = {0};
    dcb.DCBlength = sizeof(dcb);
    GetCommState(hSerial, &dcb);
    dcb.BaudRate = baud_rate;
    if (!SetCommState(hSerial, &dcb)) {
        printf("Error: Could not change baud rate to %lu\n", baud_rate);
        return false;
    }
    serial_flush_input(hSerial);
    return true;
}

// Send the file through the bootloader CLI, entered with AT+USYBL or with
// SWITCH_1 and SWITCH_2: windowed XMODEM-1K ('w') with the window that the
// bootloader reports, or XMODEM-1K ('x') if windowed is false or the bootloader
// answers ERROR to 'w'. With a new_baud_rate other than 0 the bootloader is
// first told to change its baud rate ('r'). The module is restarted with 'q'
// when the bootloader accepts the image.
static bool xmodem_send_file_cli(HANDLE hSerial, const char* filename, bool windowed,
                                 DWORD new_baud_rate) {
    if (!cli_prompt(hSerial)) {
        printf("Error: No bootloader prompt\n");
        return false;
    }

    if (new_baud_rate != 0) {
        char command[32];
        printf("Changing the bootloader baud rate to %lu...\n", new_baud_rate);
        snprintf(command, sizeof(command), "r %lu\r", new_baud_rate);
        serial_write(hSerial, (const uint8_t*)command, strlen(command));
        Sleep(500);
        if (!set_baud_rate(hSerial, new_baud_rate)) {
            return false;
        }
        if (!cli_prompt(hSerial)) {
            printf("Error: No bootloader prompt at %lu baud\n", new_baud_rate);
            return false;
        }
    }

    bool success;
    int window = windowed ? cli_command(hSerial, "w\r", "C", CLI_TIMEOUT_MS) : 0;
    if (window >= 2) {
        success = xmodem_send_windowed(hSerial, filename,
                                       (window > MAX_WINDOW) ? MAX_WINDOW : (unsigned long)window);
    } else {
        if (windowed) {
            printf("Bootloader has no windowed transfer, using XMODEM-1K\n");
            cli_wait_for(hSerial, "> ", CLI_TIMEOUT_MS);
        }
        serial_write(hSerial, (const uint8_t*)"x\r", 2);
        success = xmodem_send_file(hSerial, filename);
    }
    if (!success) {
        return false;
    }

    // The bootloader checks the image, answers OK or ERROR and gives the prompt
    if (cli_wait_for(hSerial, "> ", CLI_FINISH_TIMEOUT_MS) < 0) {
        printf("Error: The bootloader rejected the image\n");
        return false;
    }
    serial_write(hSerial, (const uint8_t*)"q\r", 2);
    return true;
}

static HANDLE init_serial_port(const char* port_name, DWORD baud_rate) {
    const char* formatted_port = format_port_name(port_name);
    printf("Opening serial port: %s\n", formatted_port);
    
    HANDLE hSerial = CreateFile(formatted_port, GENERIC_READ | GENERIC_WRITE, 0, NULL,
                               OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    
    if (hSerial == INVALID_HANDLE_VALUE) {
        printf("Error: Could not open serial port %s (tried %s)\n", port_name, formatted_port);
        DWORD error = GetLastError();
        printf("Windows error code: %lu\n", error);
        return INVALID_HANDLE_VALUE;
    }
    
    // Configure serial port
    DCB dcbSerialParams = {0};
    dcbSerialParams.DCBlength = sizeof(dcbSerialParams);
    GetCommState(hSerial, &dcbSerialParams);
    
    dcbSerialParams.BaudRate = baud_rate;
    dcbSerialParams.ByteSize = 8;
    dcbSerialParams.StopBits = ONESTOPBIT;
    dcbSerialParams.Parity = NOPARITY;
    dcbSerialParams.fDtrControl = DTR_CONTROL_ENABLE;
    dcbSerialParams.fRtsControl = RTS_CONTROL_ENABLE;
    
    if (!SetCommState(hSerial, &dcbSerialParams)) {
        printf("Error: Could not configure serial port\n");
        CloseHandle(hSerial);
        return INVALID_HANDLE_VALUE;
    }
    
    // Set default read timeout so ReadFile doesn't block forever
    COMMTIMEOUTS timeouts = {0};
    timeouts.ReadIntervalTimeout = 100;
    timeouts.ReadTotalTimeoutConstant = 2000;
    SetCommTimeouts(hSerial, &timeouts);
    
    return hSerial;
}

static bool ublox_firmware_update(const char* port_name, const char* firmware_file, DWORD baud_rate,
                                  bool windowed, bool bootloader) {
    printf("u-blox Module Firmware Update Tool v%s\n", UCX_XMODEM_VERSION);
    printf("========================================\n");
    
    // Step 1: Send AT command to enter XMODEM mode
    printf("Connecting to module...\n");
    HANDLE hSerial = init_serial_port(port_name, 115200);
    if (hSerial == INVALID_HANDLE_VALUE) {
        return false;
    }
    
    // Wait for module to be ready (opening port toggles DTR which may reset the module)
    printf("Waiting for module ready...\n");
    Sleep(500);
    serial_flush_input(hSerial);
    
    bool module_ready = false;
    for (int probe = 0; !bootloader && probe < 10; probe++) {
        if (!serial_write(hSerial, (uint8_t*)"AT\r", 3)) {
            continue;
        }
        Sleep(500);
        uint8_t probe_buf[64];
        DWORD probe_read = 0;
        ReadFile(hSerial, probe_buf, sizeof(probe_buf) - 1, &probe_read, NULL);
        probe_buf[probe_read] = '\0';
        printf("Probe %d: %s\n", probe + 1, probe_buf);
        if (strstr((char*)probe_buf, "OK") != NULL) {
            module_ready = true;
            break;
        }
        if (probe_read >= 2 && strcmp((char*)&probe_buf[probe_read - 2], "> ") == 0) {
            // The bootloader CLI answers AT with ERROR and its prompt
            bootloader = true;
            break;
        }
        Sleep(1000);
        serial_flush_input(hSerial);
    }
    
    if (!module_ready && !bootloader) {
        printf("Error: Module not responding to AT commands\n");
        CloseHandle(hSerial);
        return false;
    }
    
    uint8_t response[100];
    DWORD bytes_read = 0;
    bool success;
    if (bootloader) {
        // The bootloader CLI restarts the module after 10 s without a command
        printf("Module is in the bootloader, no AT command is sent\n");
        printf("Starting XMODEM-1K transfer at %lu baud...\n", baud_rate);
        success = xmodem_send_file_cli(hSerial, firmware_file, windowed,
                                       (baud_rate != 115200) ? baud_rate : 0);
    } else {
        char at_command[32];
        if (windowed) {
            printf("Entering the bootloader at %lu baud...\n", baud_rate);
            snprintf(at_command, sizeof(at_command), "AT+USYBL=%lu\r", baud_rate);
        } else {
            printf("Entering XMODEM mode at %lu baud...\n", baud_rate);
            snprintf(at_command, sizeof(at_command), "AT+USYFWUS=%lu\r", baud_rate);
        }
        
        if (!serial_write(hSerial, (uint8_t*)at_command, strlen(at_command))) {
            printf("Error: Failed to send AT command\n");
            CloseHandle(hSerial);
            return false;
        }
        
        Sleep(500);
        ReadFile(hSerial, response, sizeof(response) - 1, &bytes_read, NULL);
        response[bytes_read] = '\0';
        
        if (strstr((char*)response, "OK") == NULL) {
            printf("Warning: Unexpected response: %s\n", response);
        }
        
        Sleep(2000);
        
        // Step 2: Change baud rate in-place
        printf("Starting XMODEM-1K transfer at %lu baud...\n", baud_rate);
        if (!set_baud_rate(hSerial, baud_rate)) {
            CloseHandle(hSerial);
            return false;
        }
        
        success = windowed ? xmodem_send_file_cli(hSerial, firmware_file, true, 0)
                           : xmodem_send_file(hSerial, firmware_file);
    }
    CloseHandle(hSerial);
    
    if (success) {
        printf("\nFirmware update completed successfully!\n");
        
        // Step 3: Check firmware version
        printf("Checking firmware version...\n");
        Sleep(5000);
        
        for (int attempt = 0; attempt < 6; attempt++) {
            hSerial = init_serial_port(port_name, 115200);
            if (hSerial != INVALID_HANDLE_VALUE) {
                if (serial_write(hSerial, (uint8_t*)"AT+GMR\r", 7)) {
                    Sleep(1000);
                    if (ReadFile(hSerial, response, sizeof(response) - 1, &bytes_read, NULL) && bytes_read > 0) {
                        response[bytes_read] = '\0';
                        if (strstr((char*)response, "OK")) {
                            char* context = NULL;
                            char* lines = strtok_s((char*)response, "\n\r", &context);
                            while (lines != NULL) {
                                if (strlen(lines) > 0 && strcmp(lines, "OK") != 0 && strncmp(lines, "AT", 2) != 0) {
                                    printf("Firmware version: %s\n", lines);
                                    CloseHandle(hSerial);
                                    return true;
                                }
                                lines = strtok_s(NULL, "\n\r", &context);
                            }
                        }
                    }
                }
                CloseHandle(hSerial);
            }
            
            printf("Module restarting (attempt %d/6)...\n", attempt + 1);
            if (attempt < 5) Sleep(5000);
        }
    } else {
        printf("\nFirmware update failed!\n");
    }
    
    return success;
}

int main(int argc, char* argv[]) {
    // Parse leading flags: --version / -v, --debug / -d, --windowed / -w, --bootloader / -b
    bool windowed = false;
    bool bootloader = false;
    int argi = 1;
    while (argi < argc && argv[argi][0] == '-') {
        if (strcmp(argv[argi], "--version") == 0 || strcmp(argv[argi], "-v") == 0) {
            printf("ucx-xmodem %s\n", UCX_XMODEM_VERSION);
            return 0;
        } else if (strcmp(argv[argi], "--debug") == 0 || strcmp(argv[argi], "-d") == 0) {
            g_debug = true;
            argi++;
        } else if (strcmp(argv[argi], "--windowed") == 0 || strcmp(argv[argi], "-w") == 0) {
            windowed = true;
            argi++;
        } else if (strcmp(argv[argi], "--bootloader") == 0 || strcmp(argv[argi], "-b") == 0) {
            bootloader = true;
            argi++;
        } else {
            printf("Unknown option: %s\n", argv[argi]);
            return 1;
        }
    }

    if ((argc - argi) < 2) {
        const char* prog = strrchr(argv[0], '\\');
        prog = prog ? prog + 1 : argv[0];
        printf("XMODEM Sender for u-blox Module Firmware Updates (v%s)\n", UCX_XMODEM_VERSION);
        printf("Usage: %s [--debug|-d] [--windowed|-w] [--bootloader|-b] <port> <firmware_file> [baud_rate]\n", prog);
        printf("       %s --version\n", prog);
        printf("\n");
        printf("Options:\n");
        printf("  --debug, -d      Verbose protocol logging for troubleshooting\n");
        printf("  --windowed, -w   Windowed XMODEM-1K through the bootloader (AT+USYBL), if it supports it\n");
        printf("  --bootloader, -b Module is at the bootloader prompt (SWITCH_1 and SWITCH_2), no AT command is sent\n");
        printf("  --version, -v    Print tool version and exit\n");
        printf("\n");
        printf("Examples:\n");
        printf("  %s COM3 firmware.bin\n", prog);
        printf("  %s COM3 firmware.bin 115200\n", prog);
        printf("  %s --windowed COM3 firmware.bin 921600\n", prog);
        printf("  %s --bootloader COM3 firmware.bin 921600\n", prog);
        printf("  %s --debug COM22 firmware.bin\n", prog);
        return 1;
    }

    const char* port_name = argv[argi];
    const char* firmware_file = argv[argi + 1];
    DWORD baud_rate = ((argc - argi) > 2) ? atol(argv[argi + 2]) : 115200;

    if (g_debug) {
        printf("[DBG] debug logging enabled\n");
    }

    bool success = ublox_firmware_update(port_name, firmware_file, baud_rate, windowed, bootloader);
    return success ? 0 : 1;
}
