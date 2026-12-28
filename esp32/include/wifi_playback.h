#pragma once

// Included by main.cpp after the I2S driver. Network I/O and crypto belong to
// the capture loop. The TX task never blocks capture on a DMA transfer.
#include "audio_pair.h"
#include "audio_cipher.h"
#include "audio_session.h"
#include "playout.h"

namespace playback {
static AudioCipher cipher;
static AudioSession session;
static AudioSession::Command cmd;
static Playout buffer;
static uint8_t wire[1460], body[1332];
static int32_t stereo[FRAMES_PER_PACKET * CHANNELS];
static uint32_t target, lastHello;
static portMUX_TYPE guard = portMUX_INITIALIZER_UNLOCKED;
static std::atomic<bool> flush{false};
static uint32_t newest, stopped, finished, missing;
static bool initialized = false;
static_assert(sizeof(AudioPacket) + 32 == sizeof(body), "HAAU packet size mismatch");

static void writer(void*) {
  while (playbackReady.load()) {
    portENTER_CRITICAL(&guard);
    const bool clear = flush.exchange(false);
    buffer.pull(stereo, millis());
    const uint32_t done = buffer.finished();
    const uint32_t losses = buffer.missing();
    portEXIT_CRITICAL(&guard);

    if (clear && !resetPlaybackDMA()) break;
    // Check cancellation between DMA descriptors, including the last packet
    // after pull() has marked the buffer empty but TX is still in progress.
    const size_t step = txDescriptorFrames() * CHANNELS;
    for (size_t pos = 0; pos < FRAMES_PER_PACKET * CHANNELS && !flush.load(); pos += step) {
      size_t bytes = 0;
      const size_t size = step * sizeof(int32_t);
      if (i2s_channel_write(txChan, stereo + pos, size, &bytes, 40) != ESP_OK ||
          bytes != size) {
        resetPlaybackDMA();
        playbackReady.store(false);
        Serial.println("[PLAY] TX failed; playback disabled until restart");
        break;
      }
    }
    if (!playbackReady.load()) break;
    // This acknowledges I2S submission, not sound at the listener's ear.
    portENTER_CRITICAL(&guard);
    if (!flush.load()) {
      finished = done > stopped ? done : 0;
      missing = losses;
    }
    portEXIT_CRITICAL(&guard);
  }
  vTaskDelete(nullptr);
}

static void disconnect() {
  if (!target) return;
  target = 0;
  session.active = false;
  portENTER_CRITICAL(&guard);
  buffer.reset();
  flush = true;
  newest = stopped = finished = missing = 0;
  portEXIT_CRITICAL(&guard);
}

static void begin() {
  initialized = cipher.begin(AUDIO_PAIR_KEY);
  if (!initialized) {
    Serial.println("[PLAY] Pairing unavailable; no plaintext fallback");
    return;
  }
  buffer.reset(detectedSampleRate);
  if (playbackReady.load() &&
      xTaskCreatePinnedToCore(writer, "i2s_tx", 4096, nullptr, 3, nullptr, 1) != pdPASS)
    playbackReady.store(false);
  Serial.printf("[PLAY] Paired Wi-Fi audio, TX=%d\n", (int)playbackReady.load());
}

static bool sendFrame(uint8_t kind, const uint8_t* data, size_t count) {
  const size_t n = cipher.seal(kind, data, count, wire, sizeof(wire));
  return n && udp.beginPacket(IPAddress(target), MAC_UDP_PORT) &&
         udp.write(wire, n) == n && udp.endPacket();
}

static void receive() {
  // Bound per-frame work even if an unrelated device sends traffic.
  for (int i = 0; i < 5; ++i) {
    const int n = udp.parsePacket();
    if (n <= 0) break;
    if ((uint32_t)udp.remoteIP() != target || udp.remotePort() != MAC_UDP_PORT ||
        n > 710 || udp.read(wire, n) != n) {
      udp.clear();
      continue;
    }
    const size_t len = cipher.open(wire, n, body, sizeof(body));
    const uint32_t now = millis();
    if (!len || !session.receive(wire[4], body, len, now, cmd) || !playbackReady.load()) continue;
    portENTER_CRITICAL(&guard);
    if (wire[4] == AudioSession::Stop) {
      if (cmd.turn >= newest && cmd.turn > stopped) {
        buffer.stop(cmd.turn);
        stopped = newest = cmd.turn;
        finished = 0;
        flush = true;
      }
    } else if (buffer.accept(cmd.turn, cmd.seq, cmd.last, cmd.samples, millis()) && cmd.turn > newest) {
      if (newest > stopped && newest != finished) flush = true;
      newest = cmd.turn;
    }
    portEXIT_CRITICAL(&guard);
  }
}

static bool stream(uint32_t dst) {
  if (!initialized) return false;
  const uint32_t now = millis();
  if (dst != target || session.expired(now)) {
    disconnect();
    target = dst;
    uint8_t challenge[12];
    esp_fill_random(challenge, sizeof(challenge));
    session.reset(challenge);
    lastHello = now - 200;
  }
  receive();
  if (!session.active) {
    if (now - lastHello >= 200) {
      lastHello = now;
      sendFrame(AudioSession::Hello, session.id, 12);
    }
    return false;
  }
  memcpy(body, session.id, sizeof(session.id));
  portENTER_CRITICAL(&guard);
  memcpy(body + 24, &finished, 4);
  memcpy(body + 28, &missing, 4);
  portEXIT_CRITICAL(&guard);
  pkt.hdr.flags = (pkt.hdr.flags & 3) | (playbackReady.load() ? 4 : 0);
  memcpy(body + 32, &pkt, sizeof(pkt));
  return sendFrame(AudioSession::Mic, body, sizeof(body));
}
}  // namespace playback
