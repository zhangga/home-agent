#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include "esp_random.h"
#include "psa/crypto.h"

// One volatile PSA key per paired device. Use separate input/output buffers.
// The caller validates the session, message direction and sequence after open().
class AudioCipher {
 public:
  static constexpr size_t kAad = 5;  // "HAV1" + message kind
  static constexpr size_t kNonce = 12;
  static constexpr size_t kTag = 16;
  static constexpr size_t kOverhead = kAad + kNonce + kTag;

  AudioCipher() = default;
  AudioCipher(const AudioCipher&) = delete;
  AudioCipher& operator=(const AudioCipher&) = delete;
  ~AudioCipher() { clear(); }

  bool begin(const uint8_t key[32]) {
    clear();
    if (!key || psa_crypto_init() != PSA_SUCCESS) return false;
    psa_key_attributes_t attr = PSA_KEY_ATTRIBUTES_INIT;
    psa_set_key_type(&attr, PSA_KEY_TYPE_AES);
    psa_set_key_bits(&attr, 256);
    psa_set_key_usage_flags(&attr, PSA_KEY_USAGE_ENCRYPT | PSA_KEY_USAGE_DECRYPT);
    psa_set_key_algorithm(&attr, PSA_ALG_GCM);
    const psa_status_t status = psa_import_key(&attr, key, 32, &id_);
    psa_reset_key_attributes(&attr);
    return status == PSA_SUCCESS;
  }

  size_t seal(uint8_t kind, const uint8_t* plain, size_t len, uint8_t* out, size_t capacity) {
    if (mbedtls_svc_key_id_is_null(id_) || !plain || !out || !len ||
        capacity < kOverhead || len > capacity - kOverhead) return 0;
    memcpy(out, "HAV1", 4);
    out[4] = kind;
    // Send only while Wi-Fi is enabled so the hardware RNG has RF entropy.
    esp_fill_random(out + kAad, kNonce);
    size_t written = 0;
    const psa_status_t status = psa_aead_encrypt(
        id_, PSA_ALG_GCM, out + kAad, kNonce, out, kAad, plain, len,
        out + kAad + kNonce, len + kTag, &written);
    return status == PSA_SUCCESS && written == len + kTag ? len + kOverhead : 0;
  }

  size_t open(const uint8_t* data, size_t len, uint8_t* out, size_t capacity) {
    if (mbedtls_svc_key_id_is_null(id_) || !data || !out || len <= kOverhead ||
        len - kOverhead > capacity || memcmp(data, "HAV1", 4) != 0) return 0;
    const size_t expected = len - kOverhead;
    size_t written = 0;
    const psa_status_t status = psa_aead_decrypt(
        id_, PSA_ALG_GCM, data + kAad, kNonce, data, kAad, data + kAad + kNonce,
        expected + kTag, out, expected, &written);
    if (status != PSA_SUCCESS || written != expected) {
      memset(out, 0, expected);
      return 0;
    }
    return written;
  }

 private:
  mbedtls_svc_key_id_t id_ = MBEDTLS_SVC_KEY_ID_INIT;

  void clear() {
    if (!mbedtls_svc_key_id_is_null(id_)) {
      psa_destroy_key(id_);
      id_ = MBEDTLS_SVC_KEY_ID_INIT;
    }
  }
};
