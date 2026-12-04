#ifndef REDIS_SIMPLE_UTILS_SIPHASH_H_
#define REDIS_SIMPLE_UTILS_SIPHASH_H_

#include <array>
#include <bit>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <span>
#include <string_view>

namespace redis_simple::utils {
using SipHashKey = std::array<uint8_t, 16>;

namespace siphash_internal {
inline uint64_t LoadLittleEndian64(std::span<const uint8_t, 8> bytes) {
  uint64_t value = 0;
  if constexpr (std::endian::native == std::endian::little) {
    std::memcpy(&value, bytes.data(), sizeof(value));
  } else {
    for (auto byte = bytes.rbegin(); byte != bytes.rend(); ++byte) {
      value = (value << 8) | *byte;
    }
  }
  return value;
}

// The 0 to 7 trailing bytes as a little-endian word, read with at most two
// loads instead of a byte loop. Overlapping loads read some bytes twice;
// OR-ing a byte into its own position again leaves the word unchanged.
inline uint64_t LoadTail(std::span<const uint8_t> tail) {
  const size_t size = tail.size();
  if (size >= 4) {
    uint32_t low = 0;
    uint32_t high = 0;
    std::memcpy(&low, tail.data(), sizeof(low));
    std::memcpy(&high, tail.data() + size - 4, sizeof(high));
    if constexpr (std::endian::native != std::endian::little) {
      low = std::byteswap(low);
      high = std::byteswap(high);
    }
    return static_cast<uint64_t>(low) |
           (static_cast<uint64_t>(high) << (8 * (size - 4)));
  }
  if (size == 0) {
    return 0;
  }
  // Bytes 0, size / 2, and size - 1 cover every byte of a 1- to 3-byte tail.
  return static_cast<uint64_t>(tail[0]) |
         (static_cast<uint64_t>(tail[size / 2]) << (8 * (size / 2))) |
         (static_cast<uint64_t>(tail[size - 1]) << (8 * (size - 1)));
}

// SipHash's four state words, v0 to v3 in the paper.
class State {
 public:
  // k0 and k1 are the key's halves. The constants are the paper's: the
  // ASCII bytes of "somepseudorandomlygeneratedbytes".
  State(uint64_t k0, uint64_t k1)
      : v0_(k0 ^ 0x736f6d6570736575ULL),
        v1_(k1 ^ 0x646f72616e646f6dULL),
        v2_(k0 ^ 0x6c7967656e657261ULL),
        v3_(k1 ^ 0x7465646279746573ULL) {}

  template <int kRounds>
  void Absorb(uint64_t message) {
    v3_ ^= message;
    for (int round = 0; round < kRounds; ++round) {
      Round();
    }
    v0_ ^= message;
  }

  template <int kRounds>
  uint64_t Finish() {
    v2_ ^= 0xff;
    for (int round = 0; round < kRounds; ++round) {
      Round();
    }
    return v0_ ^ v1_ ^ v2_ ^ v3_;
  }

 private:
  void Round() {
    v0_ += v1_;
    v1_ = std::rotl(v1_, 13);
    v1_ ^= v0_;
    v0_ = std::rotl(v0_, 32);
    v2_ += v3_;
    v3_ = std::rotl(v3_, 16);
    v3_ ^= v2_;
    v0_ += v3_;
    v3_ = std::rotl(v3_, 21);
    v3_ ^= v0_;
    v2_ += v1_;
    v1_ = std::rotl(v1_, 17);
    v1_ ^= v2_;
    v2_ = std::rotl(v2_, 32);
  }

  uint64_t v0_;
  uint64_t v1_;
  uint64_t v2_;
  uint64_t v3_;
};

inline State KeyedState(const SipHashKey& key) {
  const std::span<const uint8_t, 16> key_bytes(key);
  return {LoadLittleEndian64(key_bytes.first<8>()),
          LoadLittleEndian64(key_bytes.last<8>())};
}

// Hashes `data` from a state already keyed. The keyed state comes by
// reference: at 32 bytes it is passed in memory, so by value each call
// copied it to the caller's stack first.
template <int kCompressionRounds, int kFinalizationRounds>
uint64_t HashFrom(const State& keyed, std::string_view data) {
  State state = keyed;
  const std::span<const uint8_t> input(
      reinterpret_cast<const uint8_t*>(data.data()), data.size());
  const size_t full_words = input.size() / 8;
  for (size_t word = 0; word < full_words; ++word) {
    state.Absorb<kCompressionRounds>(
        LoadLittleEndian64(input.subspan(word * 8).first<8>()));
  }

  uint64_t last = static_cast<uint64_t>(input.size() & 0xff) << 56;
  const std::span<const uint8_t> tail = input.subspan(full_words * 8);
  last |= LoadTail(tail);
  state.Absorb<kCompressionRounds>(last);
  return state.Finish<kFinalizationRounds>();
}
}  // namespace siphash_internal

// SipHash-c-d keyed with a 128-bit key (Aumasson and Bernstein, 2012).
// Keyed hashing keeps attackers from precomputing colliding keys that would
// degrade hash tables into long chains.
template <int kCompressionRounds, int kFinalizationRounds>
uint64_t SipHash(std::string_view data, const SipHashKey& key) {
  return siphash_internal::HashFrom<kCompressionRounds, kFinalizationRounds>(
      siphash_internal::KeyedState(key), data);
}

// Process-wide random key for hash tables, generated once on first use.
const SipHashKey& HashSeed();

// Seeded SipHash-1-2, the variant Redis uses for its dictionaries. The keyed
// starting state is computed once, so each hash starts from a copy of it.
// Always inlined, since every key lookup hashes: with link-time
// optimization, GCC otherwise calls it once its inlining budget runs out.
[[gnu::always_inline]] inline uint64_t SeededHash(std::string_view data) {
  static const siphash_internal::State kSeededState =
      siphash_internal::KeyedState(HashSeed());
  return siphash_internal::HashFrom<1, 2>(kSeededState, data);
}
}  // namespace redis_simple::utils

#endif  // REDIS_SIMPLE_UTILS_SIPHASH_H_
