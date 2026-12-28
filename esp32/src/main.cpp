#include <Arduino.h>
#include <ESPmDNS.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include <atomic>
#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "local_secrets.h"

// A checkout without a provisioning header keeps the capture-only build.
#if __has_include("audio_pair.h")
#define HOME_AGENT_PAIRED 1
#else
#define HOME_AGENT_PAIRED 0
#endif

#ifndef MAC_HOST_MDNS
#define MAC_HOST_MDNS ""
#endif

#ifndef MAC_HOST_IP
#define MAC_HOST_IP ""
#endif

// ReSpeaker XVF3800 + XIAO ESP32-S3 hardware pin mapping
static constexpr int PIN_I2C_SDA = 5;
static constexpr int PIN_I2C_SCL = 6;
static constexpr int PIN_I2S_WS  = 7;
static constexpr int PIN_I2S_BCK = 8;
static constexpr int PIN_I2S_RX  = 43;  // Data FROM XVF3800 -> ESP32-S3
// GPIO44 feeds the XVF3800 AEC reference and TLV320AIC3104 playback DIN
// in parallel. The XVF3800 I2S firmware owns codec setup, including its clock.
static constexpr int PIN_I2S_TX  = 44;

static constexpr uint8_t XVF3800_I2C_ADDR = 0x2C;
static i2s_chan_handle_t rxChan = nullptr;
static i2s_chan_handle_t txChan = nullptr;
static std::atomic<bool> playbackReady{false};
static std::atomic<bool> rxOverflow{false};

static bool IRAM_ATTR onRxOverflow(i2s_chan_handle_t, i2s_event_data_t*, void*) {
  rxOverflow.store(true, std::memory_order_relaxed);
  return false;
}

// 320 stereo frames * 2 ch * 2 bytes = 1280 bytes payload + 20 bytes header = 1300 bytes (< MTU 1472)
// At 16 kHz -> 20 ms/packet (50 pkt/s); at 48 kHz -> 6.67 ms/packet (150 pkt/s)
static constexpr size_t FRAMES_PER_PACKET = 320;
static constexpr size_t CHANNELS = 2;

struct __attribute__((packed)) AudioPacketHeader {
  char     magic[4];      // "HAAU"
  uint8_t  version;       // 1
  uint8_t  channels;      // 2 (L=Ch0, R=Ch1)
  uint8_t  bits_per_samp; // 16
  uint8_t  flags;         // bit0: 1=xvf_master(esp_slave), 0=esp_master; bit1: i2c_xvf_found
  uint32_t seq;
  uint32_t sample_rate;
  uint32_t uptime_ms;
};

struct __attribute__((packed)) AudioPacket {
  AudioPacketHeader hdr;
  int16_t pcm[FRAMES_PER_PACKET * CHANNELS];
};

static WiFiUDP udp;
static std::atomic<bool> rebindUdp{true};
static std::atomic<uint32_t> targetIpRaw{0};
static IPAddress fallbackIp;
static bool hasFallbackIp = false;
static String mdnsTargetHost;
static bool mdnsStarted = false;
static std::atomic<bool> mdnsResolvedOnce{false};
static TaskHandle_t mdnsTaskHandle = nullptr;

static constexpr const char* DEVICE_MDNS_NAME = "home-agent-mic";
static constexpr uint32_t MDNS_QUERY_TIMEOUT_MS = 1500;
static constexpr uint32_t MDNS_RETRY_INTERVAL_MS = 5000;
static constexpr uint32_t MDNS_REFRESH_INTERVAL_MS = 30000;

static int32_t i2sRawBuf[FRAMES_PER_PACKET * CHANNELS];
static AudioPacket pkt;

static String normalizeMdnsHost(const char* raw) {
  if (raw == nullptr) {
    return "";
  }
  String host(raw);
  host.trim();
  while (host.endsWith(".")) {
    host.remove(host.length() - 1);
  }
  String lower = host;
  lower.toLowerCase();
  if (lower.endsWith(".local")) {
    host.remove(host.length() - 6);
  }
  while (host.endsWith(".")) {
    host.remove(host.length() - 1);
  }
  host.trim();
  return host;
}

static bool ensureMdnsStarted() {
  if (mdnsStarted) {
    return true;
  }
  if (MDNS.begin(DEVICE_MDNS_NAME)) {
    mdnsStarted = true;
    Serial.printf("[mDNS] Started as %s.local\n", DEVICE_MDNS_NAME);
    return true;
  }
  Serial.println("[mDNS] Failed to start mDNS responder");
  return false;
}

static bool resolveMdnsOnce(uint32_t timeoutMs, bool logMiss) {
  if (mdnsTargetHost.isEmpty() || WiFi.status() != WL_CONNECTED) {
    return false;
  }
  if (!ensureMdnsStarted()) {
    return false;
  }

  IPAddress resolved = MDNS.queryHost(mdnsTargetHost, timeoutMs);
  uint32_t newRaw = (uint32_t)resolved;
  if (newRaw == 0) {
    if (logMiss) {
      Serial.printf("[mDNS] Lookup for %s.local timed out (%lu ms)\n",
                    mdnsTargetHost.c_str(), (unsigned long)timeoutMs);
    }
    return false;
  }

  uint32_t oldRaw = targetIpRaw.exchange(newRaw, std::memory_order_acq_rel);
  bool firstResolve = !mdnsResolvedOnce.exchange(true, std::memory_order_acq_rel);
  if (oldRaw == 0) {
    Serial.printf("[mDNS] Resolved %s.local -> %s\n",
                  mdnsTargetHost.c_str(), resolved.toString().c_str());
  } else if (oldRaw != newRaw) {
    IPAddress oldIp(oldRaw);
    Serial.printf("[mDNS] Target IP updated: %s -> %s (%s.local)\n",
                  oldIp.toString().c_str(), resolved.toString().c_str(), mdnsTargetHost.c_str());
  } else if (firstResolve) {
    Serial.printf("[mDNS] Confirmed %s.local -> %s\n",
                  mdnsTargetHost.c_str(), resolved.toString().c_str());
  }
  return true;
}

static void mdnsResolverTask(void* /*param*/) {
  bool wasConnected = (WiFi.status() == WL_CONNECTED);
  uint32_t lastAttemptMs = millis();
  uint32_t missCount = 0;

  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(500));

    bool connected = (WiFi.status() == WL_CONNECTED);
    if (!connected) {
      wasConnected = false;
      continue;
    }

    bool reconnected = !wasConnected;
    wasConnected = true;
    if (reconnected) {
      // Force fast retry cadence until the host is freshly confirmed after Wi-Fi reconnect
      // (e.g. when the home router reboots and the Mac reconnects a few seconds later).
      mdnsResolvedOnce.store(false, std::memory_order_release);
      missCount = 0;
      vTaskDelay(pdMS_TO_TICKS(1500));
    }

    uint32_t now = millis();
    uint32_t intervalMs = MDNS_REFRESH_INTERVAL_MS;
    if (!mdnsResolvedOnce.load(std::memory_order_acquire)) {
      intervalMs = MDNS_RETRY_INTERVAL_MS;
    } else if (missCount > 0) {
      intervalMs = 10000;
    }
    if (!reconnected && (uint32_t)(now - lastAttemptMs) < intervalMs) {
      continue;
    }

    lastAttemptMs = millis();
    bool ok = resolveMdnsOnce(MDNS_QUERY_TIMEOUT_MS, false);
    if (ok) {
      missCount = 0;
    } else {
      missCount++;
      if (missCount == 1 || (missCount % 10) == 0) {
        IPAddress curIp(targetIpRaw.load(std::memory_order_relaxed));
        Serial.printf("[mDNS] %s.local not found (misses=%lu, keeping target=%s)\n",
                      mdnsTargetHost.c_str(),
                      (unsigned long)missCount,
                      ((uint32_t)curIp != 0) ? curIp.toString().c_str() : "UNRESOLVED");
      }
    }
  }
}

static uint32_t seqNum = 0;
static uint32_t detectedSampleRate = 16000;
static bool xvfIsMaster = false;
static bool i2cXvfFound = false;

static void scanI2C() {
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL, 100000);
  Serial.println("[I2C] Scanning bus (SDA=5, SCL=6)...");
  int found = 0;
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      Serial.printf("[I2C] Found device at 0x%02X%s\n",
                    addr,
                    addr == XVF3800_I2C_ADDR ? " (XVF3800)" : (addr == 0x18 ? " (Audio Codec)" : ""));
      if (addr == XVF3800_I2C_ADDR) {
        i2cXvfFound = true;
      }
      found++;
    }
  }
  if (found == 0) {
    Serial.println("[I2C] No devices found.");
  }
}

// Probe GPIO7 (WS/LRCLK) and GPIO8 (BCLK) before starting I2S to determine
// whether XVF3800 is running i2s_master firmware (clock driven by XVF3800)
// or i2s_slave firmware (clock must be driven by ESP32-S3).
static void probeI2SClock() {
  gpio_config_t io = {};
  io.pin_bit_mask = (1ULL << PIN_I2S_WS) | (1ULL << PIN_I2S_BCK);
  io.mode = GPIO_MODE_INPUT;
  io.pull_up_en = GPIO_PULLUP_DISABLE;
  io.pull_down_en = GPIO_PULLDOWN_DISABLE;
  gpio_config(&io);

  const uint32_t windowUs = 50000;  // 50 ms measurement window
  uint32_t wsRising = 0;
  uint32_t bckTransitions = 0;
  int lastWs = gpio_get_level((gpio_num_t)PIN_I2S_WS);
  int lastBck = gpio_get_level((gpio_num_t)PIN_I2S_BCK);

  uint32_t t0 = micros();
  while ((uint32_t)(micros() - t0) < windowUs) {
    int ws = gpio_get_level((gpio_num_t)PIN_I2S_WS);
    int bck = gpio_get_level((gpio_num_t)PIN_I2S_BCK);
    if (ws && !lastWs) wsRising++;
    if (bck != lastBck) bckTransitions++;
    lastWs = ws;
    lastBck = bck;
  }

  uint32_t estHz = wsRising * (1000000UL / windowUs);
  Serial.printf("[I2S-PROBE] 50ms: WS rising=%lu (~%lu Hz), BCK transitions=%lu\n",
                (unsigned long)wsRising, (unsigned long)estHz, (unsigned long)bckTransitions);

  if (wsRising >= 200) {
    xvfIsMaster = true;
    if (estHz > 32000) {
      detectedSampleRate = 48000;
    } else {
      detectedSampleRate = 16000;
    }
    Serial.printf("[I2S-PROBE] Detected XVF3800 as I2S MASTER (%lu Hz) -> ESP32 will run as I2S SLAVE\n",
                  (unsigned long)detectedSampleRate);
  } else {
    xvfIsMaster = false;
    detectedSampleRate = 16000;
    Serial.println("[I2S-PROBE] No external WS clock -> ESP32 will run as I2S MASTER (16000 Hz)");
  }
}

// Keep TX DMA short and align every 320-frame packet to complete descriptors.
// 4 x 40 frames at 16 kHz = 10 ms, 4 x 80 at 48 kHz = 6.67 ms.
static constexpr size_t TX_DESCRIPTORS = 4;
static const int32_t silence[FRAMES_PER_PACKET * CHANNELS] = {};

static size_t txDescriptorFrames() {
  return detectedSampleRate == 48000 ? 80 : 40;
}

static esp_err_t silencePlaybackDMA() {
  const size_t bytes = txDescriptorFrames() * TX_DESCRIPTORS * CHANNELS * sizeof(int32_t);
  size_t loaded = 0;
  esp_err_t err = i2s_channel_preload_data(txChan, silence, bytes, &loaded);
  if (err != ESP_OK) return err;
  return loaded == bytes ? ESP_OK : ESP_FAIL;
}

#if HOME_AGENT_PAIRED
// Call only from the task that owns i2s_channel_write. Leave RX enabled.
static bool resetPlaybackDMA() {
  if (!playbackReady.load()) return false;
  esp_err_t err = i2s_channel_disable(txChan);
  if (err == ESP_OK) err = silencePlaybackDMA();
  if (err == ESP_OK) err = i2s_channel_enable(txChan);
  if (err != ESP_OK) {
    playbackReady.store(false);
    Serial.printf("[I2S] TX reset failed: %d, playback disabled\n", (int)err);
    return false;
  }
  return true;
}

#endif

static esp_err_t startI2S(bool duplex) {
  i2s_chan_config_t chanCfg = I2S_CHANNEL_DEFAULT_CONFIG(
      I2S_NUM_0,
      xvfIsMaster ? I2S_ROLE_SLAVE : I2S_ROLE_MASTER);
  chanCfg.dma_desc_num = TX_DESCRIPTORS;
  chanCfg.dma_frame_num = txDescriptorFrames();
  chanCfg.auto_clear = true;

  // Seeed reSpeaker_ESP32S3_USB_BRIDGE/PLAYBACK.md: with external clocks
  // both peripherals listen to the same BCLK/WS. With ESP-generated clocks
  // use one paired peripheral so only one clock source ever drives the bus.
  esp_err_t err;
  if (duplex && !xvfIsMaster) {
    err = i2s_new_channel(&chanCfg, &txChan, &rxChan);
  } else {
    if (duplex) {
      err = i2s_new_channel(&chanCfg, &txChan, nullptr);
      if (err != ESP_OK) return err;
      chanCfg.id = I2S_NUM_1;
    }
    chanCfg.dma_desc_num = 8;
    chanCfg.dma_frame_num = FRAMES_PER_PACKET;
    err = i2s_new_channel(&chanCfg, nullptr, &rxChan);
  }
  if (err != ESP_OK) return err;

  i2s_std_config_t stdCfg = {};
  stdCfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(detectedSampleRate);
  stdCfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO);
  stdCfg.slot_cfg.slot_bit_width = I2S_SLOT_BIT_WIDTH_32BIT;
  stdCfg.slot_cfg.slot_mask = I2S_STD_SLOT_BOTH;
  stdCfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  stdCfg.gpio_cfg.bclk = (gpio_num_t)PIN_I2S_BCK;
  stdCfg.gpio_cfg.ws = (gpio_num_t)PIN_I2S_WS;
  stdCfg.gpio_cfg.dout = duplex ? (gpio_num_t)PIN_I2S_TX : I2S_GPIO_UNUSED;
  stdCfg.gpio_cfg.din = (gpio_num_t)PIN_I2S_RX;

  if (duplex) {
    i2s_std_config_t txCfg = stdCfg;
    if (xvfIsMaster) {
      txCfg.gpio_cfg.din = I2S_GPIO_UNUSED;
      stdCfg.gpio_cfg.dout = I2S_GPIO_UNUSED;
    }
    err = i2s_channel_init_std_mode(txChan, &txCfg);
    if (err != ESP_OK) return err;
    err = silencePlaybackDMA();
    if (err != ESP_OK) return err;
  }
  err = i2s_channel_init_std_mode(rxChan, &stdCfg);
  if (err != ESP_OK) return err;
  i2s_event_callbacks_t callbacks = {};
  callbacks.on_recv_q_ovf = onRxOverflow;
  err = i2s_channel_register_event_callback(rxChan, &callbacks, nullptr);
  if (err != ESP_OK) return err;
  err = i2s_channel_enable(rxChan);
  if (err != ESP_OK || !duplex) return err;

  err = i2s_channel_enable(txChan);
  if (err == ESP_OK) {
    // A successful enable does not guarantee any clocks. Prove a silent
    // transfer can complete before advertising the downlink to the Mac.
    size_t written = 0;
    err = i2s_channel_write(txChan, silence, sizeof(silence), &written, 40);
    if (err == ESP_OK && written == sizeof(silence)) return ESP_OK;
    if (err == ESP_OK) err = ESP_FAIL;
    i2s_channel_disable(txChan);
  }
  i2s_channel_disable(rxChan);
  return err;
}

static void releaseI2S() {
  if (txChan) i2s_del_channel(txChan);
  if (rxChan) i2s_del_channel(rxChan);
  txChan = rxChan = nullptr;
}

static bool initI2S() {
  if (HOME_AGENT_PAIRED && i2cXvfFound) {
    const esp_err_t err = startI2S(true);
    if (err == ESP_OK) {
      playbackReady.store(true);
    } else {
      Serial.printf("[I2S] Duplex startup failed: %d, trying capture only\n", (int)err);
      releaseI2S();
    }
  }
  if (!playbackReady.load()) {
    const esp_err_t err = startI2S(false);
    if (err != ESP_OK) {
      Serial.printf("[I2S] Capture startup failed: %d\n", (int)err);
      releaseI2S();
      return false;
    }
  }

  Serial.printf("[I2S] Started: %s, %lu Hz, 32-bit stereo (BCK=%d, WS=%d, RX=%d, TX=%d)\n",
                xvfIsMaster ? "ESP32-SLAVE" : "ESP32-MASTER",
                (unsigned long)detectedSampleRate,
                PIN_I2S_BCK, PIN_I2S_WS, PIN_I2S_RX, playbackReady.load() ? PIN_I2S_TX : -1);
  return true;
}

#if HOME_AGENT_PAIRED
#include "wifi_playback.h"
#endif

static void connectWiFi() {
  WiFi.onEvent([](arduino_event_id_t event) {
    if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED || event == ARDUINO_EVENT_WIFI_STA_GOT_IP)
      rebindUdp.store(true);
  });
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // Critical: disable Wi-Fi power-save to avoid UDP audio jitter/drops
  WiFi.setAutoReconnect(true);

  Serial.printf("[WiFi] Connecting to '%s'...\n", WIFI_SSID);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
    if (millis() - t0 > 20000) {
      Serial.println("\n[WiFi] Still waiting for 2.4GHz Wi-Fi... retrying");
      WiFi.disconnect();
      WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
      t0 = millis();
    }
  }

  Serial.printf("\n[WiFi] Connected! IP=%s, RSSI=%d dBm\n",
                WiFi.localIP().toString().c_str(), WiFi.RSSI());

  mdnsTargetHost = normalizeMdnsHost(MAC_HOST_MDNS);
  hasFallbackIp = (strlen(MAC_HOST_IP) > 0) && fallbackIp.fromString(MAC_HOST_IP) && ((uint32_t)fallbackIp != 0);

  if (!mdnsTargetHost.isEmpty()) {
    Serial.printf("[mDNS] Target host: %s.local (fallback IP: %s)\n",
                  mdnsTargetHost.c_str(),
                  hasFallbackIp ? fallbackIp.toString().c_str() : "none");
    bool resolved = resolveMdnsOnce(MDNS_QUERY_TIMEOUT_MS, true);
    if (!resolved) {
      delay(200);
      resolved = resolveMdnsOnce(MDNS_QUERY_TIMEOUT_MS, true);
    }
    if (!resolved && hasFallbackIp) {
      targetIpRaw.store((uint32_t)fallbackIp, std::memory_order_release);
      Serial.printf("[mDNS] Falling back to static IP %s while retrying in background\n",
                    fallbackIp.toString().c_str());
    }
    if (mdnsTaskHandle == nullptr) {
      xTaskCreatePinnedToCore(
          mdnsResolverTask,
          "mdns_resolver",
          4096,
          nullptr,
          1,
          &mdnsTaskHandle,
          0);
    }
  } else if (hasFallbackIp) {
    targetIpRaw.store((uint32_t)fallbackIp, std::memory_order_release);
    Serial.printf("[UDP] mDNS disabled; using static MAC_HOST_IP=%s\n",
                  fallbackIp.toString().c_str());
  } else {
    Serial.println("[UDP] ERROR: Neither MAC_HOST_MDNS nor valid MAC_HOST_IP is configured!");
  }

  IPAddress initialTarget(targetIpRaw.load(std::memory_order_acquire));
  Serial.printf("[UDP] Streaming target: %s:%d\n",
                ((uint32_t)initialTarget != 0) ? initialTarget.toString().c_str() : "UNRESOLVED",
                MAC_UDP_PORT);
}

void setup() {
  Serial.begin(115200);
  delay(1500);  // Allow USB CDC serial monitor to attach
  Serial.println("\n=== home-agent ReSpeaker XVF3800 + XIAO ESP32-S3 Wi-Fi Streamer ===");

  // Wait briefly for XVF3800 to finish booting after power-on
  delay(500);
  scanI2C();
  probeI2SClock();
  initI2S();
  connectWiFi();
#if HOME_AGENT_PAIRED
  playback::begin();
#endif

  memcpy(pkt.hdr.magic, "HAAU", 4);
  pkt.hdr.version = 1;
  pkt.hdr.channels = CHANNELS;
  pkt.hdr.bits_per_samp = 16;
  pkt.hdr.flags = (xvfIsMaster ? 0x01 : 0x00) | (i2cXvfFound ? 0x02 : 0x00);
  pkt.hdr.sample_rate = detectedSampleRate;
}

void loop() {
  static uint32_t lastLogMs = 0;
  static uint32_t sentSinceLog = 0;
  static uint32_t sendErrSinceLog = 0;
  static int32_t peakCh0 = 0;
  static int32_t peakCh1 = 0;

  if (WiFi.status() != WL_CONNECTED) {
    rebindUdp.store(true);
#if HOME_AGENT_PAIRED
    playback::disconnect();
#endif
    Serial.println("[WiFi] Disconnected, waiting to reconnect...");
    delay(1000);
    return;
  }

  if (rebindUdp.exchange(false)) {
#if HOME_AGENT_PAIRED
    playback::disconnect();
#endif
    udp.stop();
    if (!udp.begin(0)) {
      rebindUdp.store(true);
      delay(250);
      return;
    }
  }

  if (rxChan == nullptr) {
    delay(500);
    return;
  }

  size_t bytesRead = 0;
  esp_err_t err = i2s_channel_read(rxChan, i2sRawBuf, sizeof(i2sRawBuf), &bytesRead, 200);
  if (err != ESP_OK || bytesRead != sizeof(i2sRawBuf)) {
    ++seqNum;
#if HOME_AGENT_PAIRED
    playback::disconnect();
#endif
    Serial.printf("[I2S] Read timeout or error: err=%d bytes=%u\n", (int)err, (unsigned)bytesRead);
    return;
  }
  if (rxOverflow.exchange(false)) {
    // Preserve a visible gap, never splice pre- and post-overrun speech.
    ++seqNum;
    return;
  }

  size_t samplesRead = bytesRead / sizeof(int32_t);
  size_t count = samplesRead < (FRAMES_PER_PACKET * CHANNELS) ? samplesRead : (FRAMES_PER_PACKET * CHANNELS);

  for (size_t i = 0; i < count; i += 2) {
    // XVF3800 32-bit I2S slot -> top 16 bits preserve signed PCM cleanly
    int16_t s0 = (int16_t)(i2sRawBuf[i] >> 16);
    int16_t s1 = (int16_t)(i2sRawBuf[i + 1] >> 16);
    pkt.pcm[i] = s0;
    pkt.pcm[i + 1] = s1;

    int32_t a0 = abs((int32_t)s0);
    int32_t a1 = abs((int32_t)s1);
    if (a0 > peakCh0) peakCh0 = a0;
    if (a1 > peakCh1) peakCh1 = a1;
  }

  pkt.hdr.seq = seqNum++;
  pkt.hdr.uptime_ms = millis();

  uint32_t dstRaw = targetIpRaw.load(std::memory_order_relaxed);
  if (dstRaw != 0) {
#if HOME_AGENT_PAIRED
    if (playback::stream(dstRaw)) sentSinceLog++;
    else if (playback::session.active) sendErrSinceLog++;
#else
    IPAddress dstIp(dstRaw);
    size_t packetBytes = sizeof(AudioPacketHeader) + count * sizeof(int16_t);
    if (udp.beginPacket(dstIp, MAC_UDP_PORT)) {
      udp.write((const uint8_t*)&pkt, packetBytes);
      if (udp.endPacket()) {
        sentSinceLog++;
      } else {
        sendErrSinceLog++;
      }
    } else {
      sendErrSinceLog++;
    }
#endif
  }

  uint32_t now = millis();
  if (now - lastLogMs >= 5000) {
    IPAddress curTarget(targetIpRaw.load(std::memory_order_relaxed));
    Serial.printf("[STREAM] seq=%lu pkt/5s=%lu err=%lu peakL=%ld peakR=%ld rssi=%d target=%s\n",
                  (unsigned long)seqNum,
                  (unsigned long)sentSinceLog,
                  (unsigned long)sendErrSinceLog,
                  (long)peakCh0,
                  (long)peakCh1,
                  WiFi.RSSI(),
                  ((uint32_t)curTarget != 0) ? curTarget.toString().c_str() : "UNRESOLVED");
    lastLogMs = now;
    sentSinceLog = 0;
    sendErrSinceLog = 0;
    peakCh0 = 0;
    peakCh1 = 0;
  }
}
