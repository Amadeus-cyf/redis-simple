#include "utils/crc64.h"

#include <array>
#include <cstddef>
#include <cstdint>
#include <string_view>

#ifdef __x86_64__
#include <cpuid.h>
#include <immintrin.h>
#elifdef __AARCH64EL__
#include <arm_neon.h>
#if defined(__linux__) && !defined(__ARM_FEATURE_AES)
#include <sys/auxv.h>
#endif
#endif

namespace redis_simple::utils {
namespace {
// The Jones polynomial, bit-reversed for the reflected algorithm.
constexpr uint64_t kReflectedPolynomial = 0x95ac9329ac4bc9b5ULL;
constexpr size_t kSlices = 8;

using Tables = std::array<std::array<uint64_t, 256>, kSlices>;

// Slice-by-8 tables: tables[0] advances the CRC by one byte, and
// tables[k] by a byte followed by k zero bytes, so eight bytes are folded in
// with eight lookups instead of eight dependent steps.
constexpr Tables MakeTables() {
  Tables tables{};
  for (uint64_t byte = 0; byte < 256; ++byte) {
    uint64_t crc = byte;
    for (int bit = 0; bit < 8; ++bit) {
      crc = (crc & 1) != 0 ? (crc >> 1) ^ kReflectedPolynomial : crc >> 1;
    }
    tables[0][byte] = crc;
  }
  for (size_t slice = 1; slice < kSlices; ++slice) {
    for (size_t byte = 0; byte < 256; ++byte) {
      const uint64_t previous = tables[slice - 1][byte];
      tables[slice][byte] = tables[0][previous & 0xff] ^ (previous >> 8);
    }
  }
  return tables;
}

constexpr Tables kTables = MakeTables();

uint64_t TableCrc(uint64_t crc, const unsigned char* bytes, size_t size) {
  while (size >= kSlices) {
    uint64_t word = 0;
    for (size_t i = 0; i < kSlices; ++i) {
      word |= static_cast<uint64_t>(bytes[i]) << (8 * i);
    }
    crc ^= word;
    crc = kTables[7][crc & 0xff] ^ kTables[6][(crc >> 8) & 0xff] ^
          kTables[5][(crc >> 16) & 0xff] ^ kTables[4][(crc >> 24) & 0xff] ^
          kTables[3][(crc >> 32) & 0xff] ^ kTables[2][(crc >> 40) & 0xff] ^
          kTables[1][(crc >> 48) & 0xff] ^ kTables[0][crc >> 56];
    bytes += kSlices;
    size -= kSlices;
  }
  for (; size > 0; --size, ++bytes) {
    crc = kTables[0][(crc ^ *bytes) & 0xff] ^ (crc >> 8);
  }
  return crc;
}

#if defined(__x86_64__) || defined(__AARCH64EL__)
// Folding with carry-less multiplies (Intel's "Fast CRC Computation for
// Generic Polynomials Using PCLMULQDQ Instruction", 2009, in the reflected
// form). A CRC is the remainder of a polynomial division, and the data, read
// as a polynomial, may be replaced by anything with the same remainder:
//
// - The CRC of data from zero is data * x^64 mod P, so data and its
//   remainder mod P have the same CRC.
// - A 16-byte block followed by d bits of data stands for block * x^d. Its
//   first eight bytes F and next eight S are F * x^64 + S (the bits are
//   reflected, so earlier bytes are higher powers), which makes it
//   F * x^(d + 64) + S * x^d. Replacing each power of x by its remainder,
//   64 bits, leaves two 64-by-64-bit carry-less products, which fit in 16
//   bytes, so the block's bits can be added (xored) to the block d bits
//   later and the first block dropped.
// - A reflected product comes out one bit lower than the polynomial
//   product: the 127 bits of a 64-by-64 product sit in bits 0 to 126. So
//   the multipliers are x^(d + 63) and x^(d - 1).
// - Extending a CRC over data gives the CRC from zero of the data with the
//   CRC xored into its first eight bytes.
//
// Four blocks are folded at a time, each 64 bytes forward onto the block in
// its place in the next 64 bytes, so four chains of multiplies run side by
// side instead of one; then the four are folded into one, and that one over
// the rest, 16 bytes at a time. The last block's CRC from zero, extended
// over the 0 to 15 bytes left, is the CRC of the whole.
constexpr size_t kBlockBytes = 16;
constexpr size_t kFoldBytes = 4 * kBlockBytes;

// x^n mod P, reflected as the CRC is: bit 63 - i holds the coefficient of
// x^i. Multiplying by x moves each coefficient one bit down, and one that
// reaches x^64 is replaced by the rest of the polynomial: one step of the
// bitwise CRC.
constexpr uint64_t ReflectedPowerOfX(int n) {
  uint64_t power = uint64_t{1} << 63;
  for (int i = 0; i < n; ++i) {
    power = (power & 1) != 0 ? (power >> 1) ^ kReflectedPolynomial : power >> 1;
  }
  return power;
}

// Multipliers for a block's first and second eight bytes, to move it 16
// bytes (d = 128) or 64 bytes (d = 512) forward.
constexpr uint64_t kOneBlockFirst = ReflectedPowerOfX(128 + 63);
constexpr uint64_t kOneBlockSecond = ReflectedPowerOfX(128 - 1);
constexpr uint64_t kLanesFirst = ReflectedPowerOfX(512 + 63);
constexpr uint64_t kLanesSecond = ReflectedPowerOfX(512 - 1);

#ifdef __x86_64__
using Block = __m128i;

[[gnu::target("pclmul"), gnu::always_inline]] inline Block LoadBlock(
    const unsigned char* bytes) {
  return _mm_loadu_si128(reinterpret_cast<const __m128i*>(bytes));
}

[[gnu::target("pclmul"), gnu::always_inline]] inline void StoreBlock(
    Block block, unsigned char* bytes) {
  _mm_storeu_si128(reinterpret_cast<__m128i*>(bytes), block);
}

[[gnu::target("pclmul"), gnu::always_inline]] inline Block MakeBlock(
    uint64_t first, uint64_t second) {
  return _mm_set_epi64x(static_cast<int64_t>(second),
                        static_cast<int64_t>(first));
}

[[gnu::target("pclmul"), gnu::always_inline]] inline Block XorBlocks(
    Block left, Block right) {
  return _mm_xor_si128(left, right);
}

// Moves `block` forward by what `multipliers` stand for, and adds `next`.
[[gnu::target("pclmul"), gnu::always_inline]] inline Block FoldBlock(
    Block block, Block multipliers, Block next) {
  return XorBlocks(XorBlocks(_mm_clmulepi64_si128(block, multipliers, 0x00),
                             _mm_clmulepi64_si128(block, multipliers, 0x11)),
                   next);
}

bool DetectCarrylessMultiply() {
  unsigned int eax = 0;
  unsigned int ebx = 0;
  unsigned int ecx = 0;
  unsigned int edx = 0;
  return __get_cpuid(1, &eax, &ebx, &ecx, &edx) != 0 && (ecx & bit_PCLMUL) != 0;
}
#else
using Block = uint64x2_t;

[[gnu::target("+aes"), gnu::always_inline]] inline Block LoadBlock(
    const unsigned char* bytes) {
  return vreinterpretq_u64_u8(vld1q_u8(bytes));
}

[[gnu::target("+aes"), gnu::always_inline]] inline void StoreBlock(
    Block block, unsigned char* bytes) {
  vst1q_u8(bytes, vreinterpretq_u8_u64(block));
}

[[gnu::target("+aes"), gnu::always_inline]] inline Block MakeBlock(
    uint64_t first, uint64_t second) {
  return vcombine_u64(vcreate_u64(first), vcreate_u64(second));
}

[[gnu::target("+aes"), gnu::always_inline]] inline Block XorBlocks(
    Block left, Block right) {
  return veorq_u64(left, right);
}

// Moves `block` forward by what `multipliers` stand for, and adds `next`.
[[gnu::target("+aes"), gnu::always_inline]] inline Block FoldBlock(
    Block block, Block multipliers, Block next) {
  const poly64x2_t halves = vreinterpretq_p64_u64(block);
  const poly64x2_t factors = vreinterpretq_p64_u64(multipliers);
  const poly128_t first =
      vmull_p64(vgetq_lane_p64(halves, 0), vgetq_lane_p64(factors, 0));
  const poly128_t second = vmull_high_p64(halves, factors);
  return XorBlocks(
      XorBlocks(vreinterpretq_u64_p128(first), vreinterpretq_u64_p128(second)),
      next);
}

// The arm64 targets of macOS (Apple silicon) and builds for a CPU with the
// cryptographic extension have PMULL; Linux says whether the CPU has it.
// Elsewhere the tables are used.
bool DetectCarrylessMultiply() {
#ifdef __ARM_FEATURE_AES
  return true;
#elifdef __linux__
  return (getauxval(AT_HWCAP) & HWCAP_PMULL) != 0;
#else
  return false;
#endif
}
#endif

// Needs at least kFoldBytes.
#ifdef __x86_64__
[[gnu::target("pclmul")]]
#else
[[gnu::target("+aes")]]
#endif
uint64_t FoldCrc(uint64_t crc, const unsigned char* bytes, size_t size) {
  // Four named lanes rather than an array: GCC drops __m128i's attributes
  // in a template argument (-Wignored-attributes).
  Block lane0 = XorBlocks(LoadBlock(bytes), MakeBlock(crc, 0));
  Block lane1 = LoadBlock(bytes + kBlockBytes);
  Block lane2 = LoadBlock(bytes + (2 * kBlockBytes));
  Block lane3 = LoadBlock(bytes + (3 * kBlockBytes));
  bytes += kFoldBytes;
  size -= kFoldBytes;
  const Block lanes_multipliers = MakeBlock(kLanesFirst, kLanesSecond);
  while (size >= kFoldBytes) {
    lane0 = FoldBlock(lane0, lanes_multipliers, LoadBlock(bytes));
    lane1 = FoldBlock(lane1, lanes_multipliers, LoadBlock(bytes + kBlockBytes));
    lane2 = FoldBlock(lane2, lanes_multipliers,
                      LoadBlock(bytes + (2 * kBlockBytes)));
    lane3 = FoldBlock(lane3, lanes_multipliers,
                      LoadBlock(bytes + (3 * kBlockBytes)));
    bytes += kFoldBytes;
    size -= kFoldBytes;
  }
  const Block one_block_multipliers =
      MakeBlock(kOneBlockFirst, kOneBlockSecond);
  Block folded = FoldBlock(lane0, one_block_multipliers, lane1);
  folded = FoldBlock(folded, one_block_multipliers, lane2);
  folded = FoldBlock(folded, one_block_multipliers, lane3);
  while (size >= kBlockBytes) {
    folded = FoldBlock(folded, one_block_multipliers, LoadBlock(bytes));
    bytes += kBlockBytes;
    size -= kBlockBytes;
  }
  std::array<unsigned char, kBlockBytes> last{};
  StoreBlock(folded, last.data());
  return TableCrc(TableCrc(0, last.data(), last.size()), bytes, size);
}
#endif
}  // namespace

namespace crc64_internal {
uint64_t TableCrc64(uint64_t crc, std::string_view data) {
  return TableCrc(crc, reinterpret_cast<const unsigned char*>(data.data()),
                  data.size());
}

bool FoldsWithCarrylessMultiply() {
#if defined(__x86_64__) || defined(__AARCH64EL__)
  static const bool kFolds = DetectCarrylessMultiply();
  return kFolds;
#else
  return false;
#endif
}
}  // namespace crc64_internal

uint64_t Crc64(uint64_t crc, std::string_view data) {
  const auto* bytes = reinterpret_cast<const unsigned char*>(data.data());
#if defined(__x86_64__) || defined(__AARCH64EL__)
  if (data.size() >= kFoldBytes &&
      crc64_internal::FoldsWithCarrylessMultiply()) {
    return FoldCrc(crc, bytes, data.size());
  }
#endif
  return TableCrc(crc, bytes, data.size());
}
}  // namespace redis_simple::utils
