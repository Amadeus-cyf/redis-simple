#ifndef ERUKV_CONTAINERS_REPLY_BUFFER_H_
#define ERUKV_CONTAINERS_REPLY_BUFFER_H_

#include <sys/uio.h>

#include <cstddef>
#include <memory>
#include <string>
#include <vector>

#include "containers/reply_chunk.h"

namespace erukv::containers {
// A client's unsent replies: one fixed main buffer, then a list of
// ReplyChunks for what does not fit, like the `buf` and `reply` list of
// Redis' client.
class ReplyBuffer {
 public:
  // The size of the main buffer and of each chunk after it, as Redis'
  // PROTO_REPLY_CHUNK_BYTES.
  static constexpr size_t kDefaultBufferSize = size_t{16} * 1024;
  static constexpr size_t kDefaultChunkSize = size_t{16} * 1024;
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
  // The size of a chunk that follows a moved or shared reply, unless its first
  // bytes need more. It often holds little, such as a CRLF or one small message
  // between two large ones: with full chunks, a client that got messages of
  // 1,100 and 50 bytes in turn held 3.7 times the bytes it had to send.
  static constexpr size_t kChunkSizeAfterOwnedReply = 256;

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
  // reply: none after ReleaseBuffer().
  size_t BufferCapacity() const {
    return (buffer_ != nullptr ? buffer_capacity_ : 0) +
           spare_count_ * chunk_size_;
  }
  size_t Append(const char* s, size_t length);
  size_t Append(std::string&& reply);
  // Queues `reply`, which must not be null, without copying it when it is
  // large enough to be moved: the buffer holds the string until it is sent.
  size_t Append(std::shared_ptr<const std::string> reply);
  // The same for a string of any size but 0, which is never copied: one that
  // many clients get costs each a list node instead of its bytes.
  size_t AppendShared(std::shared_ptr<const std::string> reply);
  // Drops the first `nwritten` unsent bytes, which have been sent.
  void Consume(size_t nwritten);
  // Replaces `blocks` with the unsent bytes in order, for writev: all of
  // them, or as many blocks from the front as one writev takes.
  void FillBlocks(std::vector<iovec>* blocks);
  bool Empty() const { return size_ == 0 && node_count_ == 0; }
  // Frees the main buffer and the spare chunks of a buffer that is Empty().
  // The next replies allocate them again.
  void ReleaseBuffer();
  // Sets the sizes of the main buffer and chunks allocated from now on, and
  // frees the spare chunks. The main buffer goes too if it holds no unsent
  // bytes, and otherwise stays until ReleaseOutgrownBuffer finds none in it.
  void Resize(size_t buffer_size, size_t chunk_size);
  // Frees the main buffer if Resize asked for another size and it holds no
  // unsent bytes, and returns whether it did. The idle sweep calls it on every
  // visit, so that Append need not look at the size.
  bool ReleaseOutgrownBuffer();
  // Frees the spare chunks unless one was taken for a reply since the
  // previous call, and returns whether it freed any. The idle sweep calls it
  // on every visit, busy client or not, so a client that stops overflowing
  // its main buffer, or overflowed it once, gives them back within a visit
  // or two.
  bool ReleaseUnusedSpares();

 private:
  size_t AppendToBuffer(const char* s, size_t length);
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
  // The size of `buffer_`, and of the next one.
  size_t buffer_capacity_;
  size_t next_capacity_;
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
}  // namespace erukv::containers

#endif  // ERUKV_CONTAINERS_REPLY_BUFFER_H_
