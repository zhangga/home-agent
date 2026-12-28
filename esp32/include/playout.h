#pragma once

#include <stdint.h>
#include <string.h>

// One authenticated session, owned by the caller. Serialize accept/stop/pull
// and clock pull from the I2S writer, once per 320 stereo frames. No allocation.
class Playout {
 public:
  explicit Playout(uint32_t sampleRate = 16000) { reset(sampleRate); }

  // Only a new session can reuse a previously stopped or completed turn ID.
  void reset() { start(0, 0, false); }

  void reset(uint32_t sampleRate) {
    // 140 ms at 16 kHz, 146.7 ms at 48 kHz. Fail closed on other rates.
    capacity_ = sampleRate == 16000 ? 7 : sampleRate == 48000 ? 22 : 0;
    reset();
  }

  bool accept(uint32_t turn, uint32_t seq, bool last, const int16_t* mono,
              uint32_t nowMs) {
    if (!mono || !turn || turn < turn_ || seq == UINT32_MAX) return false;
    if (turn > turn_) {
      if (seq >= capacity_) return false;
      start(turn, nowMs, true);
    }
    if (!live(nowMs) || seq < next_ || seq - next_ >= capacity_ ||
        seq > last_ || (last && seq < highest_)) return false;

    Slot& slot = slots_[seq % capacity_];
    if (slot.ready) return false;
    memcpy(slot.mono, mono, sizeof(slot.mono));
    slot.ready = true;
    slot.arrived = lastRx_ = nowMs;
    if (seq > highest_) highest_ = seq;
    if (last) last_ = seq;
    return true;
  }

  bool stop(uint32_t turn) {
    if (!turn || turn < turn_ || (turn == turn_ && !active_)) return false;
    // STOP can overtake the first audio packet. Remember its turn even then.
    if (turn > turn_) start(turn, 0, false);
    else discard();
    return true;
  }

  // A hole consumes its time slot as silence. Late packets can never displace
  // the following audio. Return true only for samples taken from a real packet.
  bool pull(int32_t* stereo, uint32_t nowMs) {
    if (!live(nowMs) || (!next_ && nowMs - lastPull_ < kPrerollMs)) {
      silence(stereo);
      return false;
    }
    lastPull_ = nowMs;
    Slot& slot = slots_[next_ % capacity_];
    if (!slot.ready) {
      ++missing_;
      ++next_;
      silence(stereo);
      return false;
    }

    for (unsigned i = 0; i < kSamples; ++i) {
      // Multiplication, unlike shifting negative signed samples, is defined.
      const int32_t sample = int32_t(slot.mono[i]) * 65536;
      stereo[2 * i] = stereo[2 * i + 1] = sample;
    }
    slot.ready = false;
    if (next_++ == last_) {
      finished_ = turn_;
      discard();
    }
    return true;
  }

  uint32_t finished() const { return finished_; }
  uint32_t missing() const { return missing_; }

 private:
  static constexpr unsigned kSamples = 320;
  static constexpr uint32_t kPrerollMs = 40;
  static constexpr uint32_t kStaleMs = 160;
  struct Slot {
    int16_t mono[kSamples];
    uint32_t arrived;
    bool ready;
  };
  Slot slots_[22];
  uint32_t capacity_, turn_, next_, highest_, last_, lastRx_, lastPull_;
  uint32_t missing_, finished_;
  bool active_;

  static void silence(int32_t* dest) {
    memset(dest, 0, kSamples * 2 * sizeof(*dest));
  }

  void discard() {
    active_ = false;
    memset(slots_, 0, sizeof(slots_));
  }

  void start(uint32_t turn, uint32_t nowMs, bool active) {
    discard();
    turn_ = turn;
    next_ = highest_ = missing_ = finished_ = 0;
    last_ = UINT32_MAX;
    lastRx_ = lastPull_ = nowMs;
    active_ = active;
  }

  bool live(uint32_t nowMs) {
    if (!active_) return false;
    const Slot& head = slots_[next_ % capacity_];
    // Subtract unsigned timestamps so millis() may wrap during a turn.
    if (nowMs - lastRx_ >= kStaleMs || nowMs - lastPull_ >= kStaleMs ||
        (head.ready && nowMs - head.arrived >= kStaleMs)) {
      discard();
      return false;
    }
    return true;
  }
};
