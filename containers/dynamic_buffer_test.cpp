#include "containers/dynamic_buffer.h"

#include <gtest/gtest.h>

#include <algorithm>
#include <array>
#include <cstddef>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace redis_simple::containers {
namespace {
std::array<char, 4096> MakeLineBuffer() {
  std::array<char, 4096> dynamic_buffer{};
  char c = 'a';
  for (size_t i = 0; i < dynamic_buffer.size(); ++i) {
    if ((i + 1) % 1024 == 0) {
      ++c;
      dynamic_buffer[i] = '\n';
    } else {
      dynamic_buffer[i] = c;
    }
  }
  return dynamic_buffer;
}

std::unique_ptr<DynamicBuffer> MakeFilledBuffer() {
  auto buffer = std::make_unique<DynamicBuffer>();
  const auto dynamic_buffer = MakeLineBuffer();
  buffer->Append(dynamic_buffer.data(), dynamic_buffer.size());
  return buffer;
}

std::unique_ptr<DynamicBuffer> MakeTrimmedBuffer() {
  auto buffer = MakeFilledBuffer();
  buffer->ReadLine();
  buffer->ReadLine();
  buffer->Compact();
  buffer->ReadLine();
  buffer->Compact();
  return buffer;
}
}  // namespace

TEST(DynamicBufferTest, Write) {
  auto buffer = MakeFilledBuffer();
  ASSERT_EQ(buffer->Capacity(), 4096);
  ASSERT_EQ(buffer->Size(), 4096);
  ASSERT_EQ(buffer->Consumed(), 0);
}

TEST(DynamicBufferTest, ProcessInline) {
  auto buffer = MakeFilledBuffer();
  const std::string& s = buffer->ReadLine();
  ASSERT_EQ(s.length(), 1023);
  ASSERT_EQ(s, std::string(1023, 'a'));
  ASSERT_EQ(buffer->Capacity(), 4096);
  ASSERT_EQ(buffer->Size(), 4096);
  ASSERT_EQ(buffer->Consumed(), 1024);

  const std::string& s1 = buffer->ReadLine();
  ASSERT_EQ(s1.length(), 1023);
  ASSERT_EQ(s1, std::string(1023, 'b'));
  ASSERT_EQ(buffer->Capacity(), 4096);
  ASSERT_EQ(buffer->Size(), 4096);
  ASSERT_EQ(buffer->Consumed(), 2048);

  buffer->Compact();
  ASSERT_EQ(buffer->Capacity(), 4096);
  ASSERT_EQ(buffer->Size(), 2048);
  ASSERT_EQ(buffer->Consumed(), 0);

  const std::string& s2 = buffer->ReadLine();
  ASSERT_EQ(s2.length(), 1023);
  ASSERT_EQ(s2, std::string(1023, 'c'));
}

TEST(DynamicBufferTest, ReadLineViewAvoidsCopying) {
  DynamicBuffer buffer;
  buffer.Append("PING one\r\nPING two", 18);

  const std::string_view first = buffer.ReadLineView().value_or("");
  EXPECT_EQ(first, "PING one");
  EXPECT_EQ(buffer.Consumed(), 10);

  EXPECT_FALSE(buffer.ReadLineView().has_value());
  buffer.Append("\n", 1);
  const std::string_view second = buffer.ReadLineView().value_or("");
  EXPECT_EQ(second, "PING two");
}

TEST(DynamicBufferTest, TrimProcessed) {
  const auto buffer = MakeTrimmedBuffer();
  ASSERT_EQ(buffer->Capacity(), 4096);
  ASSERT_EQ(buffer->Size(), 1024);
  ASSERT_EQ(buffer->Consumed(), 0);
}

TEST(DynamicBufferTest, Resize) {
  auto buffer = MakeTrimmedBuffer();
  std::array<char, 8192> dynamic_buffer{};
  for (size_t i = 0; i < dynamic_buffer.size(); ++i) {
    dynamic_buffer[i] = (i + 1) % 1024 == 0 ? '\n' : 'c';
  }
  ASSERT_EQ(buffer->Size(), 1024);
  buffer->Append(dynamic_buffer.data(), dynamic_buffer.size());
  ASSERT_EQ(buffer->Capacity(), 9216);
  ASSERT_EQ(buffer->Size(), 9216);
  ASSERT_EQ(buffer->Consumed(), 0);
}

TEST(DynamicBufferTest, GrowsGeometricallyForLargePayloads) {
  DynamicBuffer buffer;
  const std::string chunk(size_t{16} * 1024, 'x');
  size_t growths = 0;
  size_t capacity = buffer.Capacity();
  for (int i = 0; i < 512; ++i) {
    buffer.Append(chunk.data(), chunk.size());
    if (buffer.Capacity() != capacity) {
      ++growths;
      capacity = buffer.Capacity();
    }
  }
  EXPECT_EQ(buffer.Size(), chunk.size() * 512);
  // 8 MiB from a 4 KiB start takes about 11 doublings.
  EXPECT_LE(growths, 12);
}

TEST(DynamicBufferTest, WritableTailCommitsWrittenBytes) {
  DynamicBuffer buffer;
  buffer.Append("ab", 2);
  char* const tail = buffer.WritableTail(8192);
  ASSERT_GE(buffer.Capacity() - buffer.Size(), 8192);
  constexpr std::string_view kTail = "cd";
  std::ranges::copy(kTail, tail);
  buffer.Commit(kTail.size());
  EXPECT_EQ(buffer.View(), "abcd");
}

TEST(DynamicBufferTest, ReusesConsumedCapacityBeforeGrowing) {
  DynamicBuffer buffer;
  const std::string first(3000, 'a');
  buffer.Append(first.data(), first.size());
  buffer.Consume(2500);

  const std::string second(2000, 'b');
  buffer.Append(second.data(), second.size());

  EXPECT_EQ(buffer.Capacity(), 4096);
  EXPECT_EQ(buffer.Consumed(), 0);
  EXPECT_EQ(buffer.Size(), 2500);
  EXPECT_EQ(buffer.View(), std::string(500, 'a') + second);
}

TEST(DynamicBufferTest, CompactKeepsABufferOfUpToTheLargestSizeClass) {
  DynamicBuffer buffer;
  const std::string value(size_t{32} * 1024, 'x');
  buffer.Append(value.data(), value.size());
  const size_t capacity = buffer.Capacity();
  ASSERT_GE(capacity, value.size());
  buffer.Consume(value.size());
  buffer.Compact();
  EXPECT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.Capacity(), capacity);
}

TEST(DynamicBufferTest, CompactReleasesALargeBufferOnceItIsEmpty) {
  DynamicBuffer buffer;
  const std::string large(size_t{1} << 20, 'x');
  buffer.Append(large.data(), large.size());
  ASSERT_GE(buffer.Capacity(), large.size());

  // Unread bytes keep the buffer, whatever its size.
  buffer.Consume(large.size() - 3);
  buffer.Compact();
  EXPECT_GE(buffer.Capacity(), large.size());
  EXPECT_EQ(buffer.View(), "xxx");

  buffer.Consume(3);
  buffer.Compact();
  EXPECT_EQ(buffer.Capacity(), 0);
  EXPECT_TRUE(buffer.Empty());

  // It still grows again as needed.
  buffer.Append(large.data(), large.size());
  EXPECT_EQ(buffer.View(), large);
}

TEST(DynamicBufferTest, ReleaseFreesAnEmptyBufferUntilTheNextWrite) {
  DynamicBuffer buffer;
  buffer.Append("PING\r\n", 6);
  ASSERT_EQ(buffer.ReadLineView(), "PING");
  ASSERT_TRUE(buffer.Empty());

  buffer.Release();
  EXPECT_EQ(buffer.Capacity(), 0);
  EXPECT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.View(), "");
  EXPECT_EQ(buffer.ReadLineView(), std::nullopt);
  buffer.Compact();
  EXPECT_EQ(buffer.Capacity(), 0);

  buffer.Append("GET\r\n", 5);
  EXPECT_EQ(buffer.Capacity(), 4096);
  EXPECT_EQ(buffer.ReadLineView(), "GET");
}

TEST(DynamicBufferTest, HoldsNoStorageUntilTheFirstWrite) {
  DynamicBuffer buffer;
  EXPECT_EQ(buffer.Capacity(), 0);
  EXPECT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.View(), "");
  buffer.Compact();
  EXPECT_EQ(buffer.Capacity(), 0);

  buffer.Append("PING\r\n", 6);
  EXPECT_EQ(buffer.Capacity(), 4096);
  EXPECT_EQ(buffer.ReadLineView(), "PING");
}

TEST(DynamicBufferTest, TakeStorageMovesTheStorageAndLeavesNone) {
  DynamicBuffer lender;
  lender.WritableTail(16384);
  const size_t capacity = lender.Capacity();
  ASSERT_GE(capacity, 16384);

  DynamicBuffer borrower;
  borrower.TakeStorage(&lender);
  EXPECT_EQ(borrower.Capacity(), capacity);
  EXPECT_EQ(lender.Capacity(), 0);
  EXPECT_TRUE(lender.Empty());
  // A write that fits uses the storage taken, at the same address.
  char* const tail = borrower.WritableTail(16);
  std::ranges::copy(std::string_view("PING\r\n"), tail);
  borrower.Commit(6);
  EXPECT_EQ(borrower.Capacity(), capacity);
  EXPECT_EQ(borrower.ReadLineView(), "PING");

  // Returned once read, whatever was consumed: the bytes do not go with it.
  ASSERT_TRUE(borrower.Empty());
  lender.TakeStorage(&borrower);
  EXPECT_EQ(lender.Capacity(), capacity);
  EXPECT_TRUE(lender.Empty());
  EXPECT_EQ(lender.View(), "");
  EXPECT_EQ(borrower.Capacity(), 0);
  EXPECT_TRUE(borrower.Empty());
  EXPECT_EQ(borrower.View(), "");
  EXPECT_EQ(lender.WritableTail(16), tail);
}

TEST(DynamicBufferTest, WritableTailAllocatesAReleasedBuffer) {
  DynamicBuffer buffer;
  buffer.Release();
  char* const tail = buffer.WritableTail(8192);
  constexpr std::string_view kBytes = "abc";
  std::ranges::copy(kBytes, tail);
  buffer.Commit(kBytes.size());
  EXPECT_EQ(buffer.Capacity(), 8192);
  EXPECT_EQ(buffer.View(), "abc");
}

TEST(DynamicBufferDeathTest, RejectsReleasingUnreadBytes) {
  DynamicBuffer buffer;
  buffer.Append("abc", 3);
  EXPECT_DEATH(buffer.Release(), "Check failed");
}

TEST(DynamicBufferDeathTest, RejectsCommitBeyondCapacity) {
  DynamicBuffer buffer;
  buffer.Append("ab", 2);
  EXPECT_DEATH(buffer.Commit(buffer.Capacity()), "Check failed");
}
}  // namespace redis_simple::containers
