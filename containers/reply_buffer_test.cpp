#include "containers/reply_buffer.h"

#include <gtest/gtest.h>

#include <cstdint>
#include <memory>
#include <set>
#include <string>
#include <utility>
#include <vector>

#include "utils/posix.h"

namespace erukv::containers {
namespace {
constexpr size_t kExpectedSentAfterConsume = 5000 - (4096 - 2047) - 2000;

std::string BlockString(const iovec& block) {
  return {static_cast<const char*>(block.iov_base), block.iov_len};
}

std::unique_ptr<ReplyBuffer> MakeBufferWithMainBytes() {
  // Small sizes keep the overflow-list cases below easy to reach.
  auto reply_buffer = std::make_unique<ReplyBuffer>(4096, 1024);
  std::string s(2000, 'a');
  reply_buffer->Append(s.c_str(), 2000);
  return reply_buffer;
}

std::unique_ptr<ReplyBuffer> MakeBufferWithReplyList() {
  auto reply_buffer = MakeBufferWithMainBytes();
  std::string s1(4096, 'b');
  reply_buffer->Append(s1.c_str(), 4096);
  std::string s2(1000, 'c');
  reply_buffer->Append(s2.c_str(), 1000);
  std::string s3(24, 'c');
  reply_buffer->Append(s3.c_str(), 24);
  std::string s4(1024, 'c');
  reply_buffer->Append(s4.c_str(), 1000);
  std::string s5(1024, 'd');
  reply_buffer->Append(s5.c_str(), 1024);
  return reply_buffer;
}

}  // namespace

TEST(ReplyBufferTest, AddToBuffer) {
  auto reply_buffer = MakeBufferWithMainBytes();
  ASSERT_EQ(reply_buffer->BufferSize(), 2000);
}

TEST(ReplyBufferTest, AddToReplyList) {
  auto reply_buffer = MakeBufferWithMainBytes();
  std::string s1(4096, 'b');
  size_t r = reply_buffer->Append(s1.c_str(), 4096);
  ASSERT_EQ(r, 4096);
  ASSERT_EQ(reply_buffer->SentLength(), 0);
  ASSERT_EQ(reply_buffer->BufferSize(), 4096);
  ASSERT_EQ(reply_buffer->ReplyCount(), 1);

  // Add a new node to the reply list.
  std::string s2(1000, 'c');
  r = reply_buffer->Append(s2.c_str(), 1000);
  ASSERT_EQ(r, 1000);
  ASSERT_EQ(reply_buffer->ReplyCount(), 2);

  // No new node is created.
  std::string s3(24, 'c');
  r = reply_buffer->Append(s3.c_str(), 24);
  ASSERT_EQ(r, 24);
  ASSERT_EQ(reply_buffer->ReplyCount(), 2);

  // Add a new node with available space remained.
  std::string s4(1024, 'c');
  r = reply_buffer->Append(s4.c_str(), 1000);
  ASSERT_EQ(r, 1000);
  ASSERT_EQ(reply_buffer->BufferSize(), 4096);
  ASSERT_EQ(reply_buffer->ReplyCount(), 3);

  // Partially append to the last node and add a new node for the remaining
  // memory.
  std::string s5(1024, 'd');
  r = reply_buffer->Append(s5.c_str(), 1024);
  ASSERT_EQ(r, 1024);
  ASSERT_EQ(reply_buffer->BufferSize(), 4096);
  ASSERT_EQ(reply_buffer->ReplyCount(), 4);

  std::vector<iovec> blocks;
  reply_buffer->FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 5);
  ASSERT_EQ(BlockString(blocks[0]),
            std::string(2000, 'a').append(4096 - 2000, 'b'));
  ASSERT_EQ(blocks[0].iov_len, 4096);
  ASSERT_EQ(BlockString(blocks[1]), std::string(4096 - (4096 - 2000), 'b'));
  ASSERT_EQ(blocks[1].iov_len, 4096 - (4096 - 2000));
  ASSERT_EQ(BlockString(blocks[2]), std::string(1024, 'c'));
  ASSERT_EQ(blocks[2].iov_len, 1024);
  ASSERT_EQ(BlockString(blocks[3]),
            std::string(1000, 'c') + std::string(24, 'd'));
  ASSERT_EQ(blocks[3].iov_len, 1024);
  ASSERT_EQ(BlockString(blocks[4]), std::string(1000, 'd'));
  ASSERT_EQ(blocks[4].iov_len, 1000);
}

TEST(ReplyBufferTest, Consume) {
  auto reply_buffer = MakeBufferWithReplyList();
  EXPECT_EQ(reply_buffer->PendingBytes(), 9144);
  // Partially consume the main buffer.
  reply_buffer->Consume(2047);
  EXPECT_EQ(reply_buffer->PendingBytes(), 7097);
  ASSERT_EQ(reply_buffer->BufferSize(), 4096);
  ASSERT_EQ(reply_buffer->SentLength(), 2047);

  // Consume the rest of the main buffer and one list node.
  reply_buffer->Consume(5000);
  EXPECT_EQ(reply_buffer->PendingBytes(), 2097);
  ASSERT_EQ(reply_buffer->BufferSize(), 0);
  ASSERT_EQ(reply_buffer->SentLength(), kExpectedSentAfterConsume);
  ASSERT_EQ(reply_buffer->ReplyCount(), 3);

  std::vector<iovec> blocks;
  reply_buffer->FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  ASSERT_EQ(BlockString(blocks[0]),
            std::string(1024 - kExpectedSentAfterConsume, 'c'));
  ASSERT_EQ(blocks[0].iov_len, 1024 - kExpectedSentAfterConsume);
  ASSERT_EQ(BlockString(blocks[1]),
            std::string(1000, 'c') + std::string(24, 'd'));
  ASSERT_EQ(blocks[1].iov_len, 1024);
  ASSERT_EQ(BlockString(blocks[2]), std::string(1000, 'd'));
  ASSERT_EQ(blocks[2].iov_len, 1000);
}

TEST(ReplyBufferTest, ConsumeListNodeInMultiplePartialWrites) {
  auto reply_buffer = MakeBufferWithReplyList();
  reply_buffer->Consume(4096);

  reply_buffer->Consume(300);
  ASSERT_EQ(reply_buffer->SentLength(), 300);
  std::vector<iovec> blocks;
  reply_buffer->FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 4);
  ASSERT_EQ(blocks[0].iov_len, 1700);

  reply_buffer->Consume(400);
  ASSERT_EQ(reply_buffer->SentLength(), 700);
  reply_buffer->FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 4);
  ASSERT_EQ(BlockString(blocks[0]), std::string(1300, 'b'));
  ASSERT_EQ(blocks[0].iov_len, 1300);
}

TEST(ReplyBufferTest, AppendFillsTailBeforeAddingNode) {
  ReplyBuffer buffer(16, 1024);
  const std::string head(16, 'a');
  buffer.Append(head.data(), head.size());
  const std::string partial(333, 'd');
  buffer.Append(partial.data(), partial.size());
  ASSERT_EQ(buffer.ReplyCount(), 1);

  const std::string s(5000, 'e');
  ASSERT_EQ(buffer.Append(s.data(), s.size()), 5000);
  // The tail chunk is topped up before one node holds the remainder.
  ASSERT_EQ(buffer.ReplyCount(), 2);

  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  EXPECT_EQ(BlockString(blocks[0]), head);
  EXPECT_EQ(BlockString(blocks[1]), partial + std::string(1024 - 333, 'e'));
  EXPECT_EQ(BlockString(blocks[2]), std::string(5000 - (1024 - 333), 'e'));
}

TEST(ReplyBufferTest, MovesLargeReplyIntoOutputList) {
  ReplyBuffer buffer;
  std::string reply(8192, 'x');
  const auto original_address = reinterpret_cast<std::uintptr_t>(reply.data());

  EXPECT_EQ(buffer.Append(std::move(reply)), 8192);

  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_EQ(reinterpret_cast<std::uintptr_t>(blocks[0].iov_base),
            original_address);
  EXPECT_EQ(BlockString(blocks[0]), std::string(8192, 'x'));

  buffer.Consume(4096);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_EQ(blocks[0].iov_len, 4096);
  EXPECT_EQ(BlockString(blocks[0]), std::string(4096, 'x'));
}

TEST(ReplyBufferTest, HoldsLargeSharedReplyUntilItIsSent) {
  ReplyBuffer buffer;
  auto reply = std::make_shared<const std::string>(8192, 'x');
  buffer.Append("head", 4);

  EXPECT_EQ(buffer.Append(reply), 8192);
  buffer.Append("tail", 4);
  EXPECT_EQ(reply.use_count(), 2);
  EXPECT_EQ(buffer.PendingBytes(), 8200);

  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  EXPECT_EQ(BlockString(blocks[0]), "head");
  EXPECT_EQ(static_cast<const char*>(blocks[1].iov_base), reply->data());
  EXPECT_EQ(blocks[1].iov_len, 8192);
  EXPECT_EQ(BlockString(blocks[2]), "tail");

  buffer.Consume(4 + 4096);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 2);
  EXPECT_EQ(static_cast<const char*>(blocks[0].iov_base), reply->data() + 4096);
  EXPECT_EQ(blocks[0].iov_len, 4096);
  EXPECT_EQ(reply.use_count(), 2);

  buffer.Consume(4096);
  EXPECT_EQ(reply.use_count(), 1);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_EQ(BlockString(blocks[0]), "tail");
  buffer.Consume(4);
  EXPECT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.ReplyBytes(), 0);
}

TEST(ReplyBufferTest, AppendSharedNeverCopies) {
  ReplyBuffer buffer;
  auto reply = std::make_shared<const std::string>("small");
  buffer.Append("head", 4);
  EXPECT_EQ(buffer.AppendShared(reply), 5);
  buffer.Append("tail", 4);
  EXPECT_EQ(reply.use_count(), 2);
  EXPECT_EQ(buffer.PendingBytes(), 13);
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  EXPECT_EQ(static_cast<const char*>(blocks[1].iov_base), reply->data());
  buffer.Consume(9);
  EXPECT_EQ(reply.use_count(), 1);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_EQ(BlockString(blocks[0]), "tail");
}

TEST(ReplyBufferTest, FillsNoMoreBlocksThanOneWriteTakes) {
  ReplyBuffer buffer;
  const size_t max_blocks = utils::MaxIovCount();
  const size_t replies = max_blocks + 10;
  buffer.Append("head", 4);
  for (size_t i = 0; i < replies; ++i) {
    buffer.AppendShared(
        std::make_shared<const std::string>(std::to_string(i) + ","));
  }
  std::string expected = "head";
  for (size_t i = 0; i < replies; ++i) {
    expected += std::to_string(i) + ",";
  }
  std::string sent;
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  EXPECT_EQ(blocks.size(), max_blocks);
  while (!buffer.Empty()) {
    buffer.FillBlocks(&blocks);
    ASSERT_FALSE(blocks.empty());
    size_t bytes = 0;
    for (const iovec& block : blocks) {
      sent += BlockString(block);
      bytes += block.iov_len;
    }
    buffer.Consume(bytes);
  }
  EXPECT_EQ(sent, expected);
}

TEST(ReplyBufferTest, CopiesSmallSharedReply) {
  ReplyBuffer buffer;
  auto reply = std::make_shared<const std::string>(
      ReplyBuffer::kMinMovedReplySize - 1, 'x');

  EXPECT_EQ(buffer.Append(reply), reply->size());
  EXPECT_EQ(reply.use_count(), 1);
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_NE(static_cast<const char*>(blocks[0].iov_base), reply->data());
  EXPECT_EQ(BlockString(blocks[0]), *reply);
}

TEST(ReplyBufferTest, ReleasesSharedRepliesItNeverSent) {
  auto reply = std::make_shared<const std::string>(8192, 'x');
  {
    ReplyBuffer buffer;
    buffer.Append(reply);
    buffer.Append(reply);
    EXPECT_EQ(reply.use_count(), 3);
  }
  EXPECT_EQ(reply.use_count(), 1);
}

TEST(ReplyBufferTest, CopiesSmallMovedRepliesIntoSharedChunks) {
  ReplyBuffer buffer(16, 1024);
  for (int i = 0; i < 100; ++i) {
    EXPECT_EQ(buffer.Append(std::string("+OK\r\n")), 5);
  }
  // 16 bytes fit in the main buffer; the remaining 484 share one chunk.
  EXPECT_EQ(buffer.ReplyCount(), 1);
  EXPECT_EQ(buffer.PendingBytes(), 500);

  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  std::string sent;
  for (const auto& block : blocks) {
    sent.append(BlockString(block));
  }
  std::string expected;
  for (int i = 0; i < 100; ++i) {
    expected.append("+OK\r\n");
  }
  EXPECT_EQ(sent, expected);
}

TEST(ReplyBufferTest, ReleaseBufferFreesTheMainBufferUntilTheNextReply) {
  ReplyBuffer buffer(4096, 1024);
  EXPECT_EQ(buffer.BufferCapacity(), 4096);
  buffer.Append("+OK\r\n", 5);
  buffer.Consume(5);
  ASSERT_TRUE(buffer.Empty());

  buffer.ReleaseBuffer();
  EXPECT_EQ(buffer.BufferCapacity(), 0);
  EXPECT_TRUE(buffer.Empty());
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  EXPECT_TRUE(blocks.empty());

  // A reply larger than the main buffer fills it and overflows as before.
  const std::string reply(5000, 'x');
  EXPECT_EQ(buffer.Append(reply.data(), reply.size()), reply.size());
  EXPECT_EQ(buffer.BufferCapacity(), 4096);
  EXPECT_EQ(buffer.BufferSize(), 4096);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 2);
  EXPECT_EQ(BlockString(blocks[0]) + BlockString(blocks[1]), reply);
}

TEST(ReplyBufferTest, ResizeAppliesAtOnceToAnEmptyBuffer) {
  ReplyBuffer buffer(4096, 1024);
  buffer.Resize(100, 50);
  EXPECT_EQ(buffer.BufferCapacity(), 0);
  const std::string reply(130, 'x');
  buffer.Append(reply.data(), reply.size());
  EXPECT_EQ(buffer.BufferSize(), 100);
  EXPECT_EQ(buffer.ReplyCount(), 1);
  EXPECT_EQ(buffer.ReplyBytes(), 50);
  // The chunk has the new size, so it is kept once it is sent.
  buffer.Consume(130);
  EXPECT_EQ(buffer.BufferCapacity(), 150);
  EXPECT_FALSE(buffer.ReleaseOutgrownBuffer());
  EXPECT_EQ(buffer.BufferCapacity(), 150);
}

TEST(ReplyBufferTest, ResizeKeepsABufferWithUnsentBytesUntilItIsEmpty) {
  ReplyBuffer buffer(4096, 1024);
  // Two chunks are kept, and go with the resize.
  const std::string batch(4096 + 2048, 'a');
  for (size_t sent = 0; sent < batch.size(); sent += 1024) {
    buffer.Append(batch.data() + sent, 1024);
  }
  buffer.Consume(batch.size());
  ASSERT_EQ(buffer.BufferCapacity(), 4096 + 2048);
  buffer.Append("first", 5);
  buffer.Resize(100, 50);
  EXPECT_EQ(buffer.BufferCapacity(), 4096);
  EXPECT_FALSE(buffer.ReleaseOutgrownBuffer());

  const std::string reply(4100, 'b');
  buffer.Append(reply.data(), reply.size());
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 2);
  EXPECT_EQ(BlockString(blocks[0]) + BlockString(blocks[1]), "first" + reply);

  // The main buffer is sent and the list is not: the buffer can go.
  buffer.Consume(4096);
  EXPECT_TRUE(buffer.ReleaseOutgrownBuffer());
  EXPECT_EQ(buffer.BufferCapacity(), 0);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 1);
  EXPECT_EQ(BlockString(blocks[0]), std::string(9, 'b'));
  buffer.Consume(9);
  buffer.Append("next", 4);
  EXPECT_EQ(buffer.BufferCapacity(), 100 + 50);
  EXPECT_EQ(buffer.PendingBytes(), 4);
}

TEST(ReplyBufferTest, MovedReplyNeedsNoMainBufferAfterRelease) {
  ReplyBuffer buffer;
  buffer.ReleaseBuffer();
  std::string reply(8192, 'x');
  EXPECT_EQ(buffer.Append(std::move(reply)), 8192);
  EXPECT_EQ(buffer.BufferCapacity(), 0);
  EXPECT_EQ(buffer.ReplyCount(), 1);
}

TEST(ReplyBufferTest, ReusesSentChunksForTheNextOverflow) {
  ReplyBuffer buffer(4096, 1024);
  // Eleven replies of 512 bytes: eight fill the main buffer, two the first
  // chunk, and the last starts a second chunk.
  const std::string first(512, 'a');
  for (int i = 0; i < 11; ++i) {
    buffer.Append(first.data(), first.size());
  }
  ASSERT_EQ(buffer.ReplyCount(), 2);
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  const std::set<const void*> chunks{blocks[1].iov_base, blocks[2].iov_base};

  buffer.Consume(buffer.PendingBytes());
  ASSERT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.ReplyBytes(), 0);
  // Both chunks are kept, and count as buffer capacity until they hold a
  // reply again.
  EXPECT_EQ(buffer.BufferCapacity(), 4096 + (2 * 1024));

  const std::string second(512, 'b');
  for (int i = 0; i < 11; ++i) {
    buffer.Append(second.data(), second.size());
  }
  EXPECT_EQ(buffer.BufferCapacity(), 4096);
  EXPECT_EQ(buffer.ReplyBytes(), 2 * 1024);
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 3);
  EXPECT_EQ((std::set<const void*>{blocks[1].iov_base, blocks[2].iov_base}),
            chunks);
  EXPECT_EQ(
      BlockString(blocks[0]) + BlockString(blocks[1]) + BlockString(blocks[2]),
      std::string(size_t{11} * 512, 'b'));
}

TEST(ReplyBufferTest, KeepsAtMostTwoSentChunks) {
  ReplyBuffer buffer(4096, 1024);
  const std::string filler(4096, 'm');
  buffer.Append(filler.data(), filler.size());
  const std::string reply(1024, 'x');
  for (int i = 0; i < 5; ++i) {
    buffer.Append(reply.data(), reply.size());
  }
  ASSERT_EQ(buffer.ReplyCount(), 5);

  buffer.Consume(buffer.PendingBytes());
  ASSERT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.BufferCapacity(),
            4096 + (ReplyBuffer::kMaxSpareChunks * 1024));
}

TEST(ReplyBufferTest, KeepsOnlyDefaultSizedWritableChunks) {
  ReplyBuffer buffer(16, 1024);
  const std::string filler(16, 'm');
  buffer.Append(filler.data(), filler.size());
  // A copied reply longer than a chunk gets one of its own size.
  const std::string long_reply(3000, 'l');
  buffer.Append(long_reply.data(), long_reply.size());
  buffer.Append(std::string(ReplyBuffer::kMinMovedReplySize, 'o'));
  buffer.Append(std::make_shared<const std::string>(
      ReplyBuffer::kMinMovedReplySize, 's'));
  ASSERT_EQ(buffer.ReplyCount(), 3);

  buffer.Consume(buffer.PendingBytes());
  ASSERT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.BufferCapacity(), 16);
}

TEST(ReplyBufferTest, DoesNotKeepTheChunkAfterAMovedOrSharedReply) {
  ReplyBuffer buffer(4096, 1024);
  // A large GET: the header, the shared value, and the CRLF, which gets a
  // chunk because it must follow the value.
  buffer.Append("$4096\r\n", 7);
  buffer.Append(std::make_shared<const std::string>(
      ReplyBuffer::kMinMovedReplySize, 's'));
  buffer.Append("\r\n", 2);
  ASSERT_EQ(buffer.ReplyCount(), 2);
  buffer.Consume(buffer.PendingBytes());
  ASSERT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.BufferCapacity(), 4096);

  // The same after a moved reply, while the chunk that copied replies
  // overflow into from that one is kept.
  buffer.Append(std::string(ReplyBuffer::kMinMovedReplySize, 'o'));
  const std::string copied(1024, 'c');
  buffer.Append(copied.data(), 512);
  buffer.Append(copied.data(), copied.size());
  ASSERT_EQ(buffer.ReplyCount(), 3);
  buffer.Consume(buffer.PendingBytes());
  ASSERT_TRUE(buffer.Empty());
  EXPECT_EQ(buffer.BufferCapacity(), 4096 + 1024);

  // A chunk that is first in the list again is kept, whatever was sent
  // before it.
  buffer.ReleaseBuffer();
  buffer.Append(std::string(ReplyBuffer::kMinMovedReplySize, 'o'));
  buffer.Consume(buffer.PendingBytes());
  const std::string overflow(4096 + 512, 'v');
  buffer.Append(overflow.data(), overflow.size());
  ASSERT_EQ(buffer.ReplyCount(), 1);
  buffer.Consume(buffer.PendingBytes());
  EXPECT_EQ(buffer.BufferCapacity(), 4096 + 1024);
}

TEST(ReplyBufferTest, AlternatingSizesTakeLittleMoreThanTheirBytes) {
  ReplyBuffer buffer(1024, 4096);
  const auto large = std::make_shared<const std::string>(1100, 'l');
  const std::string small(50, 's');
  for (int count = 0; count < 100; ++count) {
    buffer.AppendShared(large);
    buffer.Append(small.data(), small.size());
  }
  EXPECT_EQ(buffer.PendingBytes(), 100 * (large->size() + small.size()));
  EXPECT_EQ(buffer.ReplyBytes(),
            100 * (large->size() + ReplyBuffer::kChunkSizeAfterOwnedReply));

  // Copied replies that go on after it fill chunks of the usual size.
  const std::string copied(1000, 'c');
  buffer.Append(copied.data(), copied.size());
  buffer.Append(copied.data(), copied.size());
  EXPECT_EQ(buffer.ReplyCount(), 201);
  EXPECT_EQ(
      buffer.ReplyBytes(),
      (100 * (large->size() + ReplyBuffer::kChunkSizeAfterOwnedReply)) + 4096);
}

TEST(ReplyBufferTest, ReleaseBufferFreesTheSentChunks) {
  ReplyBuffer buffer(4096, 1024);
  const std::string reply(4096 + 1024, 'x');
  buffer.Append(reply.data(), reply.size());
  buffer.Consume(reply.size());
  ASSERT_EQ(buffer.BufferCapacity(), 4096 + 1024);

  buffer.ReleaseBuffer();
  EXPECT_EQ(buffer.BufferCapacity(), 0);

  // The next overflow allocates its chunk again.
  buffer.Append(reply.data(), reply.size());
  EXPECT_EQ(buffer.BufferCapacity(), 4096);
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 2);
  EXPECT_EQ(BlockString(blocks[0]) + BlockString(blocks[1]), reply);
}

TEST(ReplyBufferTest, GivesAnOverflowLongerThanASpareChunkItsOwnChunk) {
  ReplyBuffer buffer(16, 32);
  const std::string first(16 + 32, 'a');
  buffer.Append(first.data(), first.size());
  buffer.Consume(first.size());
  ASSERT_EQ(buffer.BufferCapacity(), 16 + 32);

  // 100 bytes overflow, more than the kept chunk holds: they get a chunk of
  // their own size, and the kept one stays.
  const std::string second(16 + 100, 'b');
  buffer.Append(second.data(), second.size());
  EXPECT_EQ(buffer.ReplyCount(), 1);
  EXPECT_EQ(buffer.ReplyBytes(), 100);
  EXPECT_EQ(buffer.BufferCapacity(), 16 + 32);
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  ASSERT_EQ(blocks.size(), 2);
  EXPECT_EQ(BlockString(blocks[0]) + BlockString(blocks[1]), second);

  // That chunk is not kept once it is sent, and the next overflow that fits
  // takes the kept one.
  buffer.Consume(second.size());
  EXPECT_EQ(buffer.BufferCapacity(), 16 + 32);
  buffer.Append(first.data(), first.size());
  EXPECT_EQ(buffer.BufferCapacity(), 16);
  EXPECT_EQ(buffer.ReplyBytes(), 32);
}

TEST(ReplyBufferTest, ReleaseUnusedSparesKeepsChunksTakenSinceTheLastCall) {
  ReplyBuffer buffer(16, 32);
  const std::string overflow(16 + 32, 'o');
  const auto send_overflow = [&] {
    buffer.Append(overflow.data(), overflow.size());
    buffer.Consume(overflow.size());
  };
  EXPECT_FALSE(buffer.ReleaseUnusedSpares());

  // A chunk kept after one overflow, and never taken, goes at the first
  // call.
  send_overflow();
  ASSERT_EQ(buffer.BufferCapacity(), 16 + 32);
  EXPECT_TRUE(buffer.ReleaseUnusedSpares());
  EXPECT_EQ(buffer.BufferCapacity(), 16);
  EXPECT_FALSE(buffer.ReleaseUnusedSpares());

  // One taken since the previous call stays until the call after.
  send_overflow();
  send_overflow();
  EXPECT_FALSE(buffer.ReleaseUnusedSpares());
  EXPECT_EQ(buffer.BufferCapacity(), 16 + 32);
  EXPECT_TRUE(buffer.ReleaseUnusedSpares());
  EXPECT_EQ(buffer.BufferCapacity(), 16);

  // Unsent replies do not hold them back, and stay.
  send_overflow();
  buffer.Append("+OK\r\n", 5);
  EXPECT_TRUE(buffer.ReleaseUnusedSpares());
  EXPECT_EQ(buffer.BufferCapacity(), 16);
  buffer.Append(overflow.data(), overflow.size());
  EXPECT_EQ(buffer.PendingBytes(), 5 + overflow.size());
  std::vector<iovec> blocks;
  buffer.FillBlocks(&blocks);
  std::string unsent;
  for (const iovec& block : blocks) {
    unsent += BlockString(block);
  }
  EXPECT_EQ(unsent, "+OK\r\n" + overflow);
}

TEST(ReplyBufferDeathTest, RejectsReleasingUnsentReplies) {
  ReplyBuffer buffer;
  buffer.Append("+OK\r\n", 5);
  EXPECT_DEATH(buffer.ReleaseBuffer(), "Check failed");
}
}  // namespace erukv::containers
