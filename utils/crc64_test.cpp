#include "utils/crc64.h"

#include <gtest/gtest.h>

#include <cstddef>
#include <cstdint>
#include <random>
#include <string>
#include <string_view>

namespace redis_simple::utils {
namespace {
// Bit by bit, as the polynomial defines it, to check the table version.
uint64_t SlowCrc64(uint64_t crc, const std::string& data) {
  for (const char c : data) {
    crc ^= static_cast<unsigned char>(c);
    for (int bit = 0; bit < 8; ++bit) {
      crc = (crc & 1) != 0 ? (crc >> 1) ^ 0x95ac9329ac4bc9b5ULL : crc >> 1;
    }
  }
  return crc;
}

std::string RandomBytes(size_t size, std::mt19937_64* random) {
  std::string bytes(size, '\0');
  for (char& byte : bytes) {
    byte = static_cast<char>((*random)() & 0xff);
  }
  return bytes;
}

TEST(Crc64Test, MatchesRedisTestVector) {
  // Redis' crc64 self-test (src/crc64.c).
  EXPECT_EQ(Crc64(0, "123456789"), 0xe9c6d914c4b8d9caULL);
  EXPECT_EQ(Crc64(0, ""), 0);
  EXPECT_EQ(crc64_internal::TableCrc64(0, "123456789"), 0xe9c6d914c4b8d9caULL);
}

TEST(Crc64Test, MatchesBitwiseDefinitionForEveryLengthAndSplit) {
  // Past 64 bytes, where Crc64 folds with carry-less multiplies when the
  // CPU has them, and through the lengths around each multiple of 16.
  std::string data;
  for (int i = 0; i < 700; ++i) {
    data.push_back(static_cast<char>((i * 131) ^ (i >> 3)));
  }
  for (size_t length = 0; length <= data.size(); ++length) {
    const std::string prefix = data.substr(0, length);
    const uint64_t expected = SlowCrc64(0, prefix);
    EXPECT_EQ(Crc64(0, prefix), expected) << length;
    EXPECT_EQ(crc64_internal::TableCrc64(0, prefix), expected) << length;
    // Extending in two parts gives the same CRC as one pass.
    const size_t split = length / 3;
    EXPECT_EQ(Crc64(Crc64(0, prefix.substr(0, split)), prefix.substr(split)),
              expected)
        << length;
  }
}

TEST(Crc64Test, FoldingMatchesTablesFromAnyCrcAndAlignment) {
  RecordProperty("folds_with_carryless_multiply",
                 crc64_internal::FoldsWithCarrylessMultiply() ? "yes" : "no");
  // NOLINTNEXTLINE(bugprone-random-generator-seed)
  std::mt19937_64 random(42);
  const std::string data = RandomBytes(4096 + 64, &random);
  for (size_t offset = 0; offset < 16; ++offset) {
    for (size_t length = 0; length <= 4096; length += 1 + (length / 64)) {
      const std::string_view view(data.data() + offset, length);
      const uint64_t start = random();
      EXPECT_EQ(Crc64(start, view), crc64_internal::TableCrc64(start, view))
          << "offset " << offset << ", length " << length;
    }
  }
}

TEST(Crc64Test, LargeInputMatchesTablesInWritersAndReadersChunks) {
  // An RDB writer extends the CRC over 1 MiB blocks and a loader over 64 KiB
  // reads; chunks that end mid-block must not change the result.
  // NOLINTNEXTLINE(bugprone-random-generator-seed)
  std::mt19937_64 random(7);
  const std::string data = RandomBytes((size_t{3} << 20) + 1234, &random);
  const uint64_t expected = crc64_internal::TableCrc64(0, data);
  EXPECT_EQ(Crc64(0, data), expected);
  for (const size_t chunk : {size_t{1} << 20, size_t{64} << 10, size_t{1000}}) {
    uint64_t crc = 0;
    for (size_t position = 0; position < data.size(); position += chunk) {
      crc = Crc64(crc, std::string_view(data).substr(position, chunk));
    }
    EXPECT_EQ(crc, expected) << chunk;
  }
}

#if defined(__ARM_FEATURE_AES) && defined(__AARCH64EL__)
TEST(Crc64Test, FoldsOnArmBuildsWithTheCryptographicExtension) {
  EXPECT_TRUE(crc64_internal::FoldsWithCarrylessMultiply());
}
#endif
}  // namespace
}  // namespace redis_simple::utils
