#ifndef REDIS_SIMPLE_CONTAINERS_REPLY_BUFFER_H_
#define REDIS_SIMPLE_CONTAINERS_REPLY_BUFFER_H_

#include <sys/uio.h>

#include <cstddef>
#include <memory>
#include <string>
#include <vector>

#include "containers/reply_chunk.h"

namespace redis_simple::containers {
// A client's unsent replies: one main buffer, then a list of ReplyChunks
// for what does not fit, like the `buf` and `reply` list of Redis' client.
class ReplyBuffer {
 public:
  // The most the main buffer grows to, and the size of each chunk after it,
  // as Redis' PROTO_REPLY_CHUNK_BYTES.
  static constexpr size_t kDefaultBufferSize = size_t{16} * 1024;
  static constexpr size_t kDefaultChunkSize = size_t{16} * 1024;
  // The main buffer's first size, as Redis' PROTO_REPLY_MIN_BYTES, the
  // least its clientsCron shrinks a client's buffer to. The buffer is
  // allocated by the first reply, and grows to its full size the first time
  // the replies queued at once pass this. A client that only gets small
  // replies, as most do, holds 1 KiB rather than 16 KiB until the idle
  // sweep frees it.
  static constexpr size_t kFirstBufferSize = 1024;
  // Moved replies at least this large are queued without copying; smaller
  // ones are copied so pipelined replies share chunks.
  static constexpr size_t kMinMovedReplySize = size_t{4} * 1024;
  // Chunks kept once they are sent, for the replies that next overflow the
  // main buffer. Two, with the main buffer, hold 48 KiB of copied replies:
  // a pipeline of eight GETs of 4 KiB values queues 32,840 bytes, and
  // allocated and freed two chunks for every batch. A chunk that follows a
  // moved or shared reply is not kept: it holds what trails that reply (a
  // large GET's CRLF), and a client that reads one large value and goes
  // idle would hold 16 KiB more until the idle sweep.
  static constexpr size_t kMaxSpareChunks = 2;

  ReplyBuffer() : ReplyBuffer(kDefaultBufferSize, kDefaultChunkSize) {}
  ReplyBuffer(size_t buffer_size, size_t chunk_size);
  ReplyBuffer(const ReplyBuffer&) = delete;
  ReplyBuffer& operator=(const ReplyBuffer&) = delete;
  ~ReplyBuffer();

  const char* UnsentBuffer() const { return buffer_.get() + sent_; }
  size_t UnsentLength() const { return size_ - sent_; }
  size_t SentLength() const { return sent_; }
  size_t ReplyCount() const { return node_count_; }
  size_t ReplyBytes() const { return reply_bytes_; }
  size_t PendingBytes() const { return pending_bytes_; }
  size_t BufferSize() const { return size_; }
  // Bytes allocated for the main buffer and the spare chunks, which hold no
  // reply: none before the first reply and after ReleaseBuffer().
  size_t BufferCapacity() const {
    return buffer_capacity_ + spare_count_ * chunk_size_;
  }
  size_t Append(const char* s, size_t length);
  size_t Append(std::string&& reply);
  // Queues `reply`, which must not be null, without copying it when it is
  // large enough to be moved: the buffer holds the string until it is sent.
  size_t Append(std::shared_ptr<const std::string> reply);
  // Drops the first `nwritten` unsent bytes, which have been sent.
  void Consume(size_t nwritten);
  // Replaces `blocks` with the unsent bytes in order, for writev.
  void FillBlocks(std::vector<iovec>* blocks);
  bool Empty() const { return size_ == 0 && node_count_ == 0; }
  // Frees the main buffer and the spare chunks of a buffer that is Empty().
  // The next replies allocate them again, the main buffer at its first
  // size.
  void ReleaseBuffer();
  // Frees the spare chunks unless one was taken for a reply since the
  // previous call, and returns whether it freed any. The idle sweep calls it
  // on every visit, busy client or not, so a client that stops overflowing
  // its main buffer, or overflowed it once, gives them back within a visit
  // or two.
  bool ReleaseUnusedSpares();

 private:
  size_t AppendToBuffer(const char* s, size_t length);
  // Allocates the main buffer, or grows it to buffer_size_, to make room for
  // `needed` bytes in all, keeping the bytes it holds. Rare: once per client
  // until the idle sweep frees the buffer.
  [[gnu::cold, gnu::noinline]] void GrowBuffer(size_t needed);
  void AppendToList(const char* s, size_t length);
  // A writable chunk with room for `length` bytes: a spare one when it is
  // large enough. The caller sets its `used`.
  std::unique_ptr<ReplyChunk> TakeChunk(size_t length);
  size_t ConsumeBuffer(size_t nwritten);
  void ConsumeList(size_t nwritten);
  void PushNode(std::unique_ptr<ReplyChunk> node);
  void PopFront();

  // NOLINTNEXTLINE(cppcoreguidelines-avoid-c-arrays): contiguous byte buffer
  std::unique_ptr<char[]> buffer_;
  // 0 while no main buffer is allocated.
  size_t buffer_capacity_{};
  // The size the main buffer grows to.
  size_t buffer_size_;
  size_t chunk_size_;
  size_t size_{};
  // Sent bytes of the main buffer, or of the list head once it is empty.
  size_t sent_{};
  std::unique_ptr<ReplyChunk> reply_head_;
  ReplyChunk* reply_tail_{};
  size_t node_count_{};
  size_t reply_bytes_{};
  size_t pending_bytes_{};
  // Sent writable chunks of chunk_size_, linked through `next`: at most
  // kMaxSpareChunks.
  std::unique_ptr<ReplyChunk> spare_;
  size_t spare_count_{};
  // Whether a spare chunk was taken since the last ReleaseUnusedSpares().
  bool spare_taken_{};
  // Whether the chunk that preceded the list's head held a moved or shared
  // reply.
  bool head_follows_owned_reply_{};
};
}  // namespace redis_simple::containers

#endif  // REDIS_SIMPLE_CONTAINERS_REPLY_BUFFER_H_
