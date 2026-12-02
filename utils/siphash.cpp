#include "utils/siphash.h"

#include <random>

#ifdef REDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT
#include <charconv>
#include <cstdlib>
#include <string_view>
#endif

namespace redis_simple::utils {
namespace {
SipHashKey RandomKey() {
  std::random_device device;
  SipHashKey key{};
  for (size_t index = 0; index < key.size(); index += 4) {
    const uint32_t random = device();
    for (size_t byte = 0; byte < 4; ++byte) {
      key[index + byte] = static_cast<uint8_t>(random >> (8 * byte));
    }
  }
  return key;
}

#ifdef REDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT
// Two builds started with the same REDIS_SIMPLE_HASH_SEED put every key in
// the same bucket, so a comparison of their instruction counts holds no
// difference from hash placement. Only measurement builds compile this in: a
// server whose seed is known is open to hash flooding.
SipHashKey GenerateKey() {
  const char* text = std::getenv("REDIS_SIMPLE_HASH_SEED");
  if (text == nullptr) {
    return RandomKey();
  }
  const std::string_view digits = text;
  uint64_t state = 0;
  const auto [end, error] =
      std::from_chars(digits.data(), digits.data() + digits.size(), state);
  if (error != std::errc{} || end != digits.data() + digits.size()) {
    return RandomKey();
  }
  // SplitMix64, which spreads a small seed over the whole key.
  SipHashKey key{};
  for (size_t index = 0; index < key.size(); index += 8) {
    state += 0x9E3779B97F4A7C15U;
    uint64_t mixed = state;
    mixed = (mixed ^ (mixed >> 30)) * 0xBF58476D1CE4E5B9U;
    mixed = (mixed ^ (mixed >> 27)) * 0x94D049BB133111EBU;
    mixed ^= mixed >> 31;
    for (size_t byte = 0; byte < 8; ++byte) {
      key[index + byte] = static_cast<uint8_t>(mixed >> (8 * byte));
    }
  }
  return key;
}
#else
SipHashKey GenerateKey() { return RandomKey(); }
#endif
}  // namespace

const SipHashKey& HashSeed() {
  static const SipHashKey kSeed = GenerateKey();
  return kSeed;
}
}  // namespace redis_simple::utils
