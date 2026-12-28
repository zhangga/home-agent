#pragma once

#include <stdint.h>
#include <stddef.h>
#include <string.h>

// Payloads *inside* AES-GCM, little endian. See src/home_agent/wifi_audio.py.
// An OPEN echoes a fresh device challenge and adds a new host challenge.
// Never accept a playback command from a previous pair of challenges.
struct AudioSession {
  enum Kind : uint8_t { Hello = 1, Open, Mic, Ping, Play, Stop };
  uint8_t id[24] = {};
  uint32_t lastPing = 0;
  bool active = false;

  void reset(const uint8_t challenge[12]) {
    memcpy(id, challenge, 12);
    memset(id + 12, 0, 12);
    active = false;
  }

  bool expired(uint32_t now) const {
    return active && now - lastPing >= 700;
  }

  struct Command {
    uint32_t turn, seq;
    bool last;
    int16_t samples[320];
  };

  // Only called on authenticated data from the configured Mac.
  bool receive(uint8_t kind, const uint8_t* body, size_t n, uint32_t now, Command& cmd) {
    if (!active) {
      if (kind == Open && n == sizeof(id) && !memcmp(id, body, 12)) {
        memcpy(id + 12, body + 12, 12);
        lastPing = now;
        active = true;
      }
      return false;
    }
    if (n < 28 || expired(now) || memcmp(body, id, sizeof(id))) return false;
    uint32_t echoed;
    memcpy(&echoed, body + 24, 4);
    if (kind == Ping && n == 28) {
      if (now - echoed < 400 && now - echoed < now - lastPing) lastPing = echoed;
      return false;
    }
    if (kind == Stop && n == 32) {
      memcpy(&cmd.turn, body + 28, 4);
      return cmd.turn != 0;
    }
    if (kind != Play || n != 37 + sizeof(cmd.samples) || now - echoed >= 220 || body[36] > 1)
      return false;
    memcpy(&cmd.turn, body + 28, 4);
    memcpy(&cmd.seq, body + 32, 4);
    cmd.last = body[36] != 0;
    memcpy(cmd.samples, body + 37, sizeof(cmd.samples));
    return cmd.turn != 0;
  }
};
