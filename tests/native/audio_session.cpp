// c++ -std=c++17 -Wall -Wextra -Werror tests/native/audio_session.cpp -o /tmp/audio_session && /tmp/audio_session
// Tests start at the authenticated payload boundary, without a device or key.
#include "../../esp32/include/audio_session.h"
#include "../../esp32/include/playout.h"

#include <array>
#include <cassert>
#include <cstdio>
#include <vector>

using Bytes = std::vector<uint8_t>;
static_assert(AudioSession::Hello == 1 && AudioSession::Open == 2 &&
              AudioSession::Mic == 3 && AudioSession::Ping == 4 &&
              AudioSession::Play == 5 && AudioSession::Stop == 6);

static void word(Bytes& b, uint32_t x) {
  for (unsigned i = 0; i < 32; i += 8) b.push_back(uint8_t(x >> i));
}

static Bytes openBody(uint8_t challenge) {
  Bytes b(24);
  for (unsigned i = 0; i < b.size(); ++i) b[i] = challenge + i;
  return b;
}

static Bytes ping(Bytes b, uint32_t echoed) {
  word(b, echoed);
  return b;
}

static Bytes stop(Bytes b, uint32_t echoed, uint32_t turn) {
  word(b, echoed);
  word(b, turn);
  return b;
}

static Bytes play(const Bytes& id, uint32_t echoed, uint32_t turn, uint32_t seq,
                  uint8_t last) {
  Bytes b = stop(id, echoed, turn);
  word(b, seq);
  b.push_back(last);
  for (int i = 0; i < 320; ++i) {
    const uint16_t sample = uint16_t(i - 260);
    b.push_back(uint8_t(sample));
    b.push_back(uint8_t(sample >> 8));
  }
  assert(b.size() == 677);
  return b;
}

struct Device {
  AudioSession link;
  Playout queue;

  void reconnect(const Bytes& id) {
    queue.reset();
    link.reset(id.data());
    assert(!link.active && !memcmp(link.id, id.data(), 12));
    for (unsigned i = 12; i < 24; ++i) assert(link.id[i] == 0);
  }

  bool deliver(uint8_t kind, const Bytes& b, uint32_t now) {
    AudioSession::Command cmd;
    if (!link.receive(kind, b.data(), b.size(), now, cmd)) return false;
    if (kind == AudioSession::Stop) return queue.stop(cmd.turn);
    assert(kind == AudioSession::Play);
    return queue.accept(cmd.turn, cmd.seq, cmd.last, cmd.samples, now);
  }

  void open(const Bytes& id, uint32_t now) {
    // OPEN and PING update session state, but are never playback commands.
    assert(!deliver(2, id, now));
    assert(link.active && link.lastPing == now && !memcmp(link.id, id.data(), 24));
  }

  void pull(uint32_t now, bool audio) {
    std::array<int32_t, 640> dst;
    dst.fill(123);
    assert(queue.pull(dst.data(), now) == audio);
    for (int i = 0; i < 640; ++i) {
      assert(dst[i] == (audio ? (i / 2 - 260) * 65536 : 0));
    }
  }

  // Same layout as wifi_playback.h stream(): session, play stats, HAAU v1.
  Bytes mic(uint32_t seq, uint32_t now) const {
    Bytes body(link.id, link.id + 24);
    word(body, queue.finished());
    word(body, queue.missing());
    body.insert(body.end(), {'H', 'A', 'A', 'U', 1, 2, 16, 7});
    word(body, seq);
    word(body, 16000);
    word(body, now);
    body.resize(1332, 0);
    return body;
  }
};

static void handshakeAndTimeout() {
  Device d;
  const auto id = openBody(0x10);
  d.reconnect(id);
  assert(!d.deliver(5, play(id, 0, 1, 0, 1), 0));
  assert(!d.deliver(2, openBody(0x80), 1));
  for (unsigned n : {0, 12, 23, 25}) {
    Bytes wrong = id;
    wrong.resize(n);
    assert(!d.deliver(2, wrong, 2) && !d.link.active);
  }
  d.open(id, 100);
  auto otherHost = id;
  otherHost[23] ^= 1;
  assert(!d.deliver(2, otherHost, 110));
  assert(!d.deliver(4, ping(otherHost, 111), 120));
  assert(!d.deliver(5, play(otherHost, 121, 1, 0, 1), 122));
  assert(!d.deliver(4, ping(id, 130), 140));
  assert(d.link.lastPing == 130);
  assert(!d.deliver(4, ping(id, 130), 145));  // duplicate
  assert(!d.deliver(4, ping(id, 120), 150));  // older
  assert(!d.deliver(4, ping(id, 170), 160));  // future
  assert(!d.deliver(4, ping(id, 200), 600));  // too old
  assert(d.link.lastPing == 130 && !d.link.expired(829));
  assert(d.link.expired(830));
  assert(!d.deliver(4, ping(id, 830), 830));
  assert(!d.deliver(5, play(id, 830, 1, 0, 1), 830));
  assert(!d.deliver(6, stop(id, 830, 1), 830));
  assert(d.link.expired(831));
}

static void decodeAndAcknowledge() {
  Device d;
  const auto id = openBody(0x20);
  d.reconnect(id);
  d.open(id, 10);
  const uint32_t turn = 0x11223344;
  const auto packet = play(id, 30, turn, 0, 0);
  for (auto n : {0, 23, 27, 28, 36, 37, 676, 678}) {
    Bytes wrong = packet;
    wrong.resize(n);
    assert(!d.deliver(5, wrong, 31));
  }
  assert(!d.deliver(3, packet, 32));
  assert(!d.deliver(5, play(id, 33, 0, 0, 1), 34));
  assert(!d.deliver(5, play(id, 33, turn, 0, 2), 34));
  assert(!d.deliver(5, packet, 250));  // 220 ms budget exhausted
  assert(!d.deliver(5, play(id, 260, turn, 0, 1), 259));
  const auto first = play(id, 260, turn, 0, 0);
  assert(d.deliver(5, first, 265));
  assert(!d.deliver(5, first, 266));
  assert(d.deliver(5, play(id, 280, turn, 2, 1), 285));
  d.pull(305, true);
  assert(!d.deliver(5, first, 309));
  d.pull(325, false);
  d.pull(345, true);
  assert(!d.deliver(5, first, 350));
  auto ack = d.mic(7, 350);
  const uint8_t expected[] = {0x44, 0x33, 0x22, 0x11, 1, 0, 0, 0,
                              'H', 'A', 'A', 'U', 1, 2, 16, 7};
  assert(!memcmp(ack.data() + 24, expected, sizeof(expected)));
}

static void cancelAndReconnect() {
  Device d;
  const auto a = openBody(0x01), b = openBody(0x02);
  d.reconnect(a);
  d.open(a, 100);
  assert(d.deliver(5, play(a, 105, 1, 0, 1), 106));
  assert(!d.deliver(6, stop(a, 110, 0), 111));
  assert(d.deliver(6, stop(a, 110, 1), 111));
  assert(!d.deliver(5, play(a, 105, 1, 0, 1), 112));
  d.pull(155, false);
  assert(!d.queue.finished());
  assert(d.deliver(5, play(a, 160, 2, 0, 1), 161));
  d.reconnect(b);  // disconnect with a pending frame
  d.pull(205, false);
  assert(!d.deliver(2, a, 206) && !d.link.active);
  d.open(b, 210);
  assert(!d.deliver(5, play(a, 160, 2, 0, 1), 211));
  assert(d.deliver(5, play(b, 210, 1, 0, 1), 215));
  assert(!d.deliver(6, stop(a, 110, 1), 216));
  d.pull(255, true);
  assert(d.queue.finished() == 1);
}

static void millisWrap() {
  Device d;
  const auto id = openBody(0x3c);
  d.reconnect(id);
  d.open(id, UINT32_MAX - 100);
  assert(!d.deliver(4, ping(id, UINT32_MAX - 5), 4));
  assert(d.link.lastPing == UINT32_MAX - 5);
  assert(d.deliver(5, play(id, UINT32_MAX - 4, 1, 0, 1), 5));
  d.pull(45, true);
  assert(!d.link.expired(693) && d.link.expired(694));
}

int main() {
  handshakeAndTimeout();
  decodeAndAcknowledge();
  cancelAndReconnect();
  millisWrap();
  std::puts("AudioSession + Playout OK");
}
