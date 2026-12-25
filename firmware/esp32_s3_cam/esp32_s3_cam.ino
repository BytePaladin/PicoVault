/*
 * PicoVault (v8) — ESP32-S3 CAM Offload Node (RBD-2765 N16R8 + OV2640)
 *
 * Receives compact JSON commands from Raspberry Pi Pico W over UART1
 * (GPIO 2 RX <- Pico GP4 TX, GPIO 1 TX -> Pico GP5 RX @ 115200 baud),
 * captures a 640x480 VGA JPEG in OPI PSRAM, streams a chunked multipart
 * HTTPS POST directly to Cloudinary, and returns the resulting HTTPS URL
 * over UART1 so the RP2040 never buffers image bytes in SRAM.
 */

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include "esp_camera.h"

#include "camera_pins.h"
#include "config.h"

static const char *CLOUDINARY_HOST = "api.cloudinary.com";
static const uint16_t CLOUDINARY_PORT = 443;
static const uint32_t SOCKET_TIMEOUT_S = 10;
static const size_t UPLOAD_CHUNK_SIZE = 4096;
static const size_t UART_RX_MAX_LEN = 512;

// Optional: Replace setInsecure() with client.setCACert(CLOUDINARY_ROOT_CA)
// if you want to pin DigiCert Global Root G2 / GlobalSign Root CA in flash.
// static const char *CLOUDINARY_ROOT_CA = "-----BEGIN CERTIFICATE-----\n...\n-----END CERTIFICATE-----\n";

static bool g_cam_ready = false;
static String g_uart_line;
static uint32_t g_capture_seq = 0;

// ---------------------------------------------------------------------------
// Minimal JSON Helpers (Zero external library dependencies)
// ---------------------------------------------------------------------------
static String jsonEscape(const String &src) {
  String out;
  out.reserve(src.length() + 8);
  for (size_t i = 0; i < src.length(); i++) {
    char c = src[i];
    if (c == '\\') out += "\\\\";
    else if (c == '"') out += "\\\"";
    else if (c == '\n') out += "\\n";
    else if (c == '\r') out += "\\r";
    else if (c == '\t') out += "\\t";
    else out += c;
  }
  return out;
}

static String extractJsonString(const String &json, const String &key) {
  String pat = "\"" + key + "\"";
  int kpos = json.indexOf(pat);
  if (kpos < 0) return "";
  int colon = json.indexOf(':', kpos + pat.length());
  if (colon < 0) return "";
  int i = colon + 1;
  while (i < (int)json.length() && (json[i] == ' ' || json[i] == '\t')) i++;
  if (i >= (int)json.length() || json[i] != '"') return "";
  i++;
  String val;
  while (i < (int)json.length()) {
    char c = json[i++];
    if (c == '\\' && i < (int)json.length()) {
      char esc = json[i++];
      if (esc == 'u') {
        val += '?';
      } else {
        val += esc;
      }
      continue;
    }
    if (c == '"') break;
    val += c;
  }
  return val;
}

static int extractJsonInt(const String &json, const String &key, int fallback) {
  String pat = "\"" + key + "\"";
  int kpos = json.indexOf(pat);
  if (kpos < 0) return fallback;
  int colon = json.indexOf(':', kpos + pat.length());
  if (colon < 0) return fallback;
  int i = colon + 1;
  while (i < (int)json.length() && (json[i] == ' ' || json[i] == '\t')) i++;
  String num;
  while (i < (int)json.length() && (isDigit(json[i]) || json[i] == '-')) {
    num += json[i++];
  }
  return num.length() > 0 ? num.toInt() : fallback;
}

static String sanitizeTag(const String &s, const String &fallback) {
  String out;
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_') {
      out += c;
    }
  }
  return out.length() > 0 ? out : fallback;
}

// ---------------------------------------------------------------------------
// OV2640 Initialization & Fresh VGA Capture
// ---------------------------------------------------------------------------
static bool initCamera() {
  camera_config_t cfg = {};
  cfg.ledc_channel = LEDC_CHANNEL_0;
  cfg.ledc_timer = LEDC_TIMER_0;
  cfg.pin_d0 = Y2_GPIO_NUM;
  cfg.pin_d1 = Y3_GPIO_NUM;
  cfg.pin_d2 = Y4_GPIO_NUM;
  cfg.pin_d3 = Y5_GPIO_NUM;
  cfg.pin_d4 = Y6_GPIO_NUM;
  cfg.pin_d5 = Y7_GPIO_NUM;
  cfg.pin_d6 = Y8_GPIO_NUM;
  cfg.pin_d7 = Y9_GPIO_NUM;
  cfg.pin_xclk = XCLK_GPIO_NUM;
  cfg.pin_pclk = PCLK_GPIO_NUM;
  cfg.pin_vsync = VSYNC_GPIO_NUM;
  cfg.pin_href = HREF_GPIO_NUM;
  cfg.pin_sccb_sda = SIOD_GPIO_NUM;
  cfg.pin_sccb_scl = SIOC_GPIO_NUM;
  cfg.pin_pwdn = PWDN_GPIO_NUM;
  cfg.pin_reset = RESET_GPIO_NUM;
  cfg.xclk_freq_hz = 20000000;
  cfg.pixel_format = PIXFORMAT_JPEG;
  cfg.frame_size = FRAMESIZE_VGA;  // 640x480
  cfg.jpeg_quality = 12;

  if (psramFound()) {
    cfg.fb_location = CAMERA_FB_IN_PSRAM;
    cfg.fb_count = 1;
    cfg.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  } else {
    cfg.fb_location = CAMERA_FB_IN_DRAM;
    cfg.fb_count = 1;
    cfg.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  }

  esp_err_t err = esp_camera_init(&cfg);
  if (err != ESP_OK) {
    Serial.printf("[CAM] esp_camera_init failed: 0x%x\n", err);
    return false;
  }
  Serial.printf("[CAM] OV2640 VGA ready (PSRAM free: %u bytes)\n", ESP.getFreePsram());
  return true;
}

static bool ensureWiFiConnected(uint32_t timeoutMs = 8000) {
  if (WiFi.status() == WL_CONNECTED) return true;
  WiFi.disconnect(false);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - start) < timeoutMs) {
    delay(200);
  }
  return WiFi.status() == WL_CONNECTED;
}

// ---------------------------------------------------------------------------
// Chunked HTTPS Multipart Upload to Cloudinary
// ---------------------------------------------------------------------------
static String buildFormField(const String &boundary, const String &name, const String &val) {
  return "--" + boundary + "\r\n"
         "Content-Disposition: form-data; name=\"" + name + "\"\r\n\r\n" +
         val + "\r\n";
}

static bool uploadFrameToCloudinary(
    camera_fb_t *fb,
    const String &kioskId,
    int boxId,
    const String &kind,
    const String &flatNo,
    const String &bookingId,
    String &outUrl,
    String &outError) {
  if (!fb || !fb->buf || fb->len == 0) {
    outError = "Empty camera frame";
    return false;
  }
  if (!ensureWiFiConnected()) {
    outError = "Wi-Fi offline";
    return false;
  }

  String cloudName = String(CLOUDINARY_CLOUD_NAME);
  cloudName.trim();
  if (cloudName.length() == 0 || cloudName == "YOUR_CLOUDINARY_CLOUD_NAME") {
    outError = "CLOUDINARY_CLOUD_NAME not configured";
    return false;
  }

  g_capture_seq++;
  String kindLower = kind;
  kindLower.toLowerCase();
  String safeKiosk = sanitizeTag(kioskId, "kiosk-01");
  String safeFlat = sanitizeTag(flatNo, "NA");
  String safeBooking = sanitizeTag(bookingId, "NA");
  String publicId = safeKiosk + "_box" + String(boxId) + "_" + sanitizeTag(kindLower, "snap") + "_" + String(millis()) + "_" + String(g_capture_seq);
  String boundary = "----PicoVaultBoundary" + String(millis(), HEX);

  String preBody;
  preBody += buildFormField(boundary, "upload_preset", CLOUDINARY_UPLOAD_PRESET);
  preBody += buildFormField(boundary, "public_id", publicId);
  preBody += buildFormField(boundary, "folder", "smart_locker/" + safeKiosk);
  preBody += buildFormField(
      boundary,
      "context",
      "box=" + String(boxId) + "|kind=" + sanitizeTag(kind, "SNAP") + "|flat=" + safeFlat + "|booking=" + safeBooking);
  preBody += "--" + boundary + "\r\n";
  preBody += "Content-Disposition: form-data; name=\"file\"; filename=\"" + publicId + ".jpg\"\r\n";
  preBody += "Content-Type: image/jpeg\r\n\r\n";

  String postBody = "\r\n--" + boundary + "--\r\n";
  size_t totalLen = preBody.length() + fb->len + postBody.length();

  WiFiClientSecure client;
  // Use setInsecure() to avoid root CA rotation lockouts on embedded flash.
  // Optional hardening: comment out setInsecure() and call client.setCACert(CLOUDINARY_ROOT_CA).
  client.setInsecure();
  client.setTimeout(SOCKET_TIMEOUT_S * 1000UL);
  client.setHandshakeTimeout(SOCKET_TIMEOUT_S);

  Serial.printf("[CAM] Captured %u bytes; connecting to %s...\n", (unsigned)fb->len, CLOUDINARY_HOST);
  if (!client.connect(CLOUDINARY_HOST, CLOUDINARY_PORT, SOCKET_TIMEOUT_S * 1000)) {
    outError = "TLS connect failed to api.cloudinary.com";
    Serial.println("[HTTP] " + outError);
    return false;
  }

  // Send HTTP request headers
  client.print("POST /v1_1/" + cloudName + "/image/upload HTTP/1.1\r\n");
  client.print("Host: " + String(CLOUDINARY_HOST) + "\r\n");
  client.print("Content-Type: multipart/form-data; boundary=" + boundary + "\r\n");
  client.print("Content-Length: " + String(totalLen) + "\r\n");
  client.print("Connection: close\r\n\r\n");

  // Stream form prefix + JPEG frame buffer in chunks + closing boundary
  client.print(preBody);
  size_t offset = 0;
  while (offset < fb->len) {
    size_t n = fb->len - offset;
    if (n > UPLOAD_CHUNK_SIZE) n = UPLOAD_CHUNK_SIZE;
    size_t written = client.write(fb->buf + offset, n);
    if (written == 0) {
      client.stop();
      outError = "HTTPS socket write aborted mid-upload";
      Serial.println("[HTTP] " + outError);
      return false;
    }
    offset += written;
  }
  client.print(postBody);
  client.flush();
  Serial.println("[HTTP] Payload sent, reading Cloudinary response...");

  // Read HTTP status & response body with explicit deadline (byte-by-byte header parse)
  uint32_t deadline = millis() + (SOCKET_TIMEOUT_S * 1000UL);
  String statusLine = "";
  String headerLine = "";
  bool headersDone = false;
  String respBody;

  while (millis() < deadline && (client.connected() || client.available())) {
    if (!client.available()) {
      delay(10);
      continue;
    }
    int ch = client.read();
    if (ch < 0) {
      continue;
    }
    if (!headersDone) {
      if (ch == '\n') {
        headerLine.trim();
        if (statusLine.length() == 0) {
          statusLine = headerLine;
          Serial.println("[HTTP] " + statusLine);
        } else if (headerLine.length() == 0) {
          headersDone = true;
        }
        headerLine = "";
      } else if (ch != '\r') {
        headerLine += (char)ch;
      }
    } else {
      if (respBody.length() < 4096) {
        respBody += (char)ch;
      } else {
        break;
      }
    }
  }
  client.stop();

  if (statusLine.indexOf("200") < 0 && statusLine.indexOf("201") < 0) {
    outError = statusLine.length() > 0 ? ("HTTP error: " + statusLine) : "Cloudinary HTTP timeout";
    Serial.println("[HTTP] Failed: " + outError);
    return false;
  }

  outUrl = extractJsonString(respBody, "secure_url");
  if (outUrl.length() == 0) {
    outError = "Cloudinary response missing secure_url";
    Serial.println("[HTTP] Body: " + respBody.substring(0, 240));
    return false;
  }
  return true;
}

static void sendCaptureResult(
    const String &reqId,
    bool ok,
    int boxId,
    const String &kind,
    const String &bookingId,
    const String &flatNo,
    const String &url,
    const String &errMsg) {
  String out = "{";
  out += "\"cmd\":\"CAPTURE_RESULT\"";
  out += ",\"req_id\":\"" + jsonEscape(reqId) + "\"";
  out += ",\"ok\":" + String(ok ? "true" : "false");
  out += ",\"box_id\":" + String(boxId);
  out += ",\"kind\":\"" + jsonEscape(kind) + "\"";
  out += ",\"booking_id\":\"" + jsonEscape(bookingId) + "\"";
  out += ",\"flat_no\":\"" + jsonEscape(flatNo) + "\"";
  if (ok) {
    out += ",\"url\":\"" + jsonEscape(url) + "\"";
    out += ",\"source\":\"cloudinary\"";
  } else {
    out += ",\"error\":\"" + jsonEscape(errMsg) + "\"";
  }
  out += "}\n";

  Serial1.print(out);
  Serial.println("[UART1 TX] " + out);
}

static void handleCaptureCommand(const String &line) {
  String reqId = extractJsonString(line, "req_id");
  String kioskId = extractJsonString(line, "kiosk_id");
  int boxId = extractJsonInt(line, "box_id", 1);
  String kind = extractJsonString(line, "kind");
  String flatNo = extractJsonString(line, "flat_no");
  String bookingId = extractJsonString(line, "booking_id");

  if (kioskId.length() == 0) kioskId = "kiosk-01";
  if (kind.length() == 0) kind = "DROP_OFF";

  if (!g_cam_ready) {
    sendCaptureResult(reqId, false, boxId, kind, bookingId, flatNo, "", "OV2640 not initialized");
    return;
  }

  // Flush stale frame from double-buffered PSRAM ring before grabbing current view
  camera_fb_t *stale = esp_camera_fb_get();
  if (stale) {
    esp_camera_fb_return(stale);
    stale = nullptr;
  }

  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    sendCaptureResult(reqId, false, boxId, kind, bookingId, flatNo, "", "esp_camera_fb_get failed");
    return;
  }

  String url;
  String err;
  bool ok = uploadFrameToCloudinary(fb, kioskId, boxId, kind, flatNo, bookingId, url, err);

  // Guaranteed frame buffer return on every success and failure path
  esp_camera_fb_return(fb);
  fb = nullptr;

  sendCaptureResult(reqId, ok, boxId, kind, bookingId, flatNo, url, err);
}

static void processUartLine(const String &line) {
  if (!line.startsWith("{") || !line.endsWith("}")) {
    return;
  }
  Serial.println("[UART1 RX] " + line);
  String cmd = extractJsonString(line, "cmd");
  cmd.toUpperCase();

  if (cmd == "PING") {
    String reqId = extractJsonString(line, "req_id");
    String resp = "{\"cmd\":\"PONG\",\"req_id\":\"" + jsonEscape(reqId) +
                  "\",\"ok\":true,\"wifi_ok\":" + String(WiFi.status() == WL_CONNECTED ? "true" : "false") +
                  ",\"cam_ok\":" + String(g_cam_ready ? "true" : "false") +
                  ",\"psram_free\":" + String(ESP.getFreePsram()) + "}\n";
    Serial1.print(resp);
    Serial.print("[UART1 TX] " + resp);
    return;
  }

  if (cmd == "CAPTURE") {
    handleCaptureCommand(line);
  }
}

void setup() {
  Serial.begin(115200);
  Serial1.begin(UART_BAUD, SERIAL_8N1, UART_RX_PIN, UART_TX_PIN);
  g_uart_line.reserve(UART_RX_MAX_LEN);

  Serial.println("\n[BOOT] PicoVault ESP32-S3 CAM (RBD-2765 N16R8)");
  g_cam_ready = initCamera();

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("[WIFI] Connecting");
  uint32_t start = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - start) < 12000) {
    delay(250);
    Serial.print(".");
  }
  Serial.println(WiFi.status() == WL_CONNECTED ? (" Connected: " + WiFi.localIP().toString()) : " Will retry on demand");
}

void loop() {
  while (Serial1.available()) {
    char c = (char)Serial1.read();
    if (c == '\n') {
      g_uart_line.trim();
      if (g_uart_line.length() > 0) {
        processUartLine(g_uart_line);
      }
      g_uart_line = "";
    } else if (c != '\r') {
      if (g_uart_line.length() < UART_RX_MAX_LEN) {
        g_uart_line += c;
      } else {
        g_uart_line = "";
      }
    }
  }
  delay(5);
}
