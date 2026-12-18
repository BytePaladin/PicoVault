"""Locked hardware pinout and protocol constants for PicoVault v8 (RP2040)."""

FIRMWARE_VERSION = "v8.1-pico"
DEFAULT_KIOSK_ID = "kiosk-01"

# ---------------------------------------------------------------------------
# Protocol & Sensor Thresholds (Exact parity with simulator/mock_locker.py)
# ---------------------------------------------------------------------------
TCRT_THRESHOLD_U16 = 30000        # Threshold for parcel detection (0-65535)
TCRT_ACTIVE_LOW = False           # True: <= threshold = parcel; False: >= threshold = parcel (3-pin IR jumps HIGH >30000 on parcel)
TCRT_EMPTY_ADC_NOMINAL = 58000    # Empty box nominal reading (Active-LOW)
TCRT_PARCEL_ADC_NOMINAL = 14000   # Parcel present nominal reading (Active-LOW)
TCRT_SAMPLE_COUNT = 7             # Odd count for median spike rejection

def is_parcel_adc(adc_raw):
    """Return True when 16-bit ADC value indicates a parcel on the floor sensor."""
    val = int(adc_raw)
    if TCRT_ACTIVE_LOW:
        return val <= TCRT_THRESHOLD_U16
    return val >= TCRT_THRESHOLD_U16

OVERHEAT_THRESHOLD_C = 32.0       # DS18B20 overheat threshold
TEMP_POLL_INTERVAL_S = 10         # 1-Wire polling interval

BAD_PIN_MAX_ATTEMPTS = 3          # 3 consecutive wrong PINs -> lockout
BAD_PIN_LOCKOUT_S = 30            # 30-second keypad lockout duration

# ---------------------------------------------------------------------------
# Actuator & Input Timing
# ---------------------------------------------------------------------------
SERVO_FREQ_HZ = 50
SERVO_LOCK_ANGLE = 0
SERVO_UNLOCK_ANGLE = 90
SERVO_LOCK_US = 500               # 0 deg pulse width (microseconds)
SERVO_UNLOCK_US = 1450            # 90 deg pulse width (microseconds)
SERVO_DETACH_MS = 650             # Auto-detach PWM to prevent servo buzz/brownout
CAMERA_STAGGER_MS = SERVO_DETACH_MS + 50  # Delay UART1 CAPTURE until servo PWM detaches (prevents 5V brownout)

REED_DEBOUNCE_MS = 50
KEYPAD_SCAN_MS = 25
KEYPAD_DEBOUNCE_MS = 35
PIN_LENGTH = 6
PORTAL_HOLD_MS = 5000             # Hold '*' for 5s to launch Wi-Fi AP portal

# ---------------------------------------------------------------------------
# Network, Storage & Captive Portal Constants
# ---------------------------------------------------------------------------
SECRETS_FILE = "secrets.json"
STATE_FILE = "state.json"
AP_SSID = "PicoVault-Setup"
AP_IP = "192.168.4.1"
WIFI_CONNECT_TIMEOUT_S = 20
NTP_RETRY_INTERVAL_S = 300
MQTT_KEEPALIVE_S = 30
MQTT_PING_INTERVAL_S = 15
CAMERA_TIMEOUT_MS = 12000

# ---------------------------------------------------------------------------
# Locked 19-GPIO RP2040 Pinout Map (Zero peripheral / PWM slice conflicts)
# ---------------------------------------------------------------------------
# SSD1306 OLED (I2C0)
OLED_I2C_ID = 0
OLED_SDA_PIN = 0                  # GP0
OLED_SCL_PIN = 1                  # GP1
OLED_ADDR = 0x3C
OLED_WIDTH = 128
OLED_HEIGHT = 64

# DS18B20 1-Wire Temperature Sensor (3-pin breakout has onboard pull-up; bare probe needs 4.7k to 3V3)
DS18B20_PIN = 2                   # GP2
DS18B20_GPIO_STR = "GP2"

# ESP32-S3 CAM UART1 Link (GP4 TX -> ESP32 GPIO2 RX, GP5 RX <- ESP32 GPIO1 TX)
UART_ID = 1
UART_BAUD = 115200
UART_TX_PIN = 4                   # GP4
UART_RX_PIN = 5                   # GP5
UART_MAX_LINE_BYTES = 512

# 4x4 Matrix Keypad (Rows = GP6..GP9 outputs, Cols = GP10..GP13 pull-up inputs)
KEYPAD_ROW_PINS = (6, 7, 8, 9)
KEYPAD_COL_PINS = (10, 11, 12, 13)
KEYPAD_MAP = (
    ("1", "2", "3", "A"),
    ("4", "5", "6", "B"),
    ("7", "8", "9", "C"),
    ("*", "0", "#", "D"),
)

# Per-Box Hardware Mapping (matches api/kiosk/snapshot.js & mock_locker.py)
BOX_PINS = {
    1: {
        "tcrt_pin": 26, "tcrt_gpio": "GP26",    # ADC0
        "reed_pin": 16, "reed_gpio": "GP16",    # MC-38 Reed
        "servo_pin": 14, "servo_gpio": "GP14",  # PWM Slice 7A
    },
    2: {
        "tcrt_pin": 27, "tcrt_gpio": "GP27",    # ADC1
        "reed_pin": 19, "reed_gpio": "GP19",    # MC-38 Reed
        "servo_pin": 18, "servo_gpio": "GP18",  # PWM Slice 1A
    },
}

PINOUT = {
    1: {
        "tcrt_gpio": BOX_PINS[1]["tcrt_gpio"],
        "reed_gpio": BOX_PINS[1]["reed_gpio"],
        "servo_gpio": BOX_PINS[1]["servo_gpio"],
    },
    2: {
        "tcrt_gpio": BOX_PINS[2]["tcrt_gpio"],
        "reed_gpio": BOX_PINS[2]["reed_gpio"],
        "servo_gpio": BOX_PINS[2]["servo_gpio"],
    },
    "ds18b20_gpio": DS18B20_GPIO_STR,
    "esp32_uart": "UART1",
}

ALL_USED_GPIOS = (
    OLED_SDA_PIN,
    OLED_SCL_PIN,
    DS18B20_PIN,
    UART_TX_PIN,
    UART_RX_PIN,
) + KEYPAD_ROW_PINS + KEYPAD_COL_PINS + (
    BOX_PINS[1]["servo_pin"],
    BOX_PINS[1]["reed_pin"],
    BOX_PINS[1]["tcrt_pin"],
    BOX_PINS[2]["servo_pin"],
    BOX_PINS[2]["reed_pin"],
    BOX_PINS[2]["tcrt_pin"],
)
