// c++ -std=c++17 -Wall -Wextra -Werror tests/native/playout.cpp -o /tmp/playout && /tmp/playout
#include "../../esp32/include/playout.h"

#include <algorithm>
#include <array>
#include <cassert>
#include <cstdio>

using Audio = std::array<int16_t, 320>;
using Stereo = std::array<int32_t, 640>;

static Audio payload(int16_t level) {
  Audio mono;
  mono.fill(level);
  mono[0] = INT16_MIN;
  mono[319] = INT16_MAX;
  return mono;
}

static void expectSilence(Playout& q, uint32_t t) {
  Stereo out;
  out.fill(123456);
  assert(!q.pull(out.data(), t));
  assert(std::all_of(out.begin(), out.end(), [](int32_t v) { return v == 0; }));
}

static void expectAudio(Playout& q, uint32_t t, const Audio& mono) {
  Stereo out;
  assert(q.pull(out.data(), t));
  for (unsigned i = 0; i < mono.size(); ++i) {
    assert(out[2 * i] == int32_t(mono[i]) * 65536);
    assert(out[2 * i + 1] == out[2 * i]);
  }
}

static void reorderAndLoss() {
  Playout q;
  auto pos = payload(23), neg = payload(-10);
  expectSilence(q, 0);
  assert(!q.accept(0, 0, false, pos.data(), 0));
  assert(!q.accept(1, 0, false, nullptr, 0));
  assert(q.accept(1, 1, false, neg.data(), 10));
  assert(!q.accept(1, 1, false, pos.data(), 11));
  assert(q.accept(1, 0, false, pos.data(), 12));
  expectSilence(q, 49);
  expectAudio(q, 50, pos);
  assert(q.accept(1, 3, true, pos.data(), 60));
  assert(!q.accept(1, 4, false, pos.data(), 61));
  assert(!q.accept(1, 2, true, pos.data(), 62));
  expectAudio(q, 70, neg);
  expectSilence(q, 90);
  assert(q.missing() == 1 && !q.finished());
  assert(!q.accept(1, 2, false, neg.data(), 91));
  expectAudio(q, 110, pos);
  assert(q.finished() == 1 && q.missing() == 1);
  assert(!q.accept(1, 0, false, pos.data(), 120));
  expectSilence(q, 130);

  // Lost first packet, but the terminal frame is still playable.
  assert(q.accept(2, 1, true, neg.data(), 150));
  assert(!q.finished() && !q.missing());
  expectSilence(q, 190);
  expectAudio(q, 210, neg);
  assert(q.finished() == 2 && q.missing() == 1);
}

static void cancelAndReplace() {
  Playout q;
  auto a = payload(1), b = payload(2);
  assert(q.stop(1));
  assert(!q.stop(1) && !q.accept(1, 0, false, a.data(), 10));
  assert(q.accept(2, 0, false, a.data(), 20));
  assert(q.accept(2, 1, true, a.data(), 25));
  expectAudio(q, 60, a);
  assert(q.stop(2));
  expectSilence(q, 80);
  assert(!q.finished() && !q.accept(2, 1, true, a.data(), 90));
  assert(q.accept(3, 0, false, a.data(), 100));
  assert(q.accept(4, 0, true, b.data(), 110));
  assert(!q.stop(3) && !q.accept(3, 1, true, a.data(), 111));
  expectSilence(q, 140);
  expectAudio(q, 150, b);
  assert(q.finished() == 4);
  q.reset();
  assert(!q.finished() && !q.missing());
  assert(q.accept(1, 0, true, a.data(), 160));
  expectAudio(q, 200, a);
}

static void stalled() {
  Playout q;
  auto a = payload(-7);
  assert(q.accept(1, 0, false, a.data(), 0));
  expectAudio(q, 40, a);
  for (unsigned t = 60; t <= 160; t += 20) expectSilence(q, t);
  assert(!q.accept(1, 6, true, a.data(), 161));
  assert(!q.finished() && q.missing() == 5);
  assert(q.accept(2, 0, true, a.data(), 200));
  expectSilence(q, 400);
  assert(!q.finished());
  assert(q.accept(3, 0, false, a.data(), 500));
  assert(q.accept(3, 1, false, a.data(), 630));
  assert(!q.accept(3, 2, true, a.data(), 661));
  expectSilence(q, 662);
  // No individual interruption lasted 160ms, but one queued frame did.
  assert(q.accept(4, 0, false, a.data(), 700));
  assert(q.accept(4, 1, false, a.data(), 720));
  expectAudio(q, 820, a);
  assert(q.accept(4, 2, true, a.data(), 821));
  expectSilence(q, 900);
  assert(!q.finished());
}

static void continuous(uint32_t rate, uint32_t capacity) {
  Playout q(44100);
  auto a = payload(-3);
  assert(!q.accept(1, 0, true, a.data(), 0));
  q.reset(rate);
  uint32_t start = UINT32_MAX - 25;
  assert(!q.accept(1, capacity, false, a.data(), start));
  assert(q.accept(1, 0, true, a.data(), start));
  expectSilence(q, start + 39);
  expectAudio(q, start + 40, a);
  assert(q.finished() == 1);
  q.reset();

  // Keep just over 40 ms of frames queued over many ring revolutions and
  // wrap millis() during the initial pre-roll.
  const uint32_t lead = rate / 8000;
  const uint32_t count = 1000;
  for (uint32_t i = 0; i < count + lead; ++i) {
    uint32_t now = start + i * 320000 / rate;
    if (i < count) {
      const auto packet = payload(i);
      assert(q.accept(1, i, i == count - 1, packet.data(), now));
      const uint32_t head = i < lead ? 0 : i - lead;
      assert(!q.accept(1, head + capacity, false, packet.data(), now));
    }
    if (i < lead) expectSilence(q, now);
    else expectAudio(q, now, payload(i - lead));
  }
  assert(q.finished() == 1 && !q.missing());
}

int main() {
  reorderAndLoss();
  cancelAndReplace();
  stalled();
  continuous(16000, 7);
  continuous(48000, 22);
  std::puts("Playout OK");
}
