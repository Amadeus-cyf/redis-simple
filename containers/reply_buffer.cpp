#include "containers/reply_buffer.h"

#include <algorithm>
#include <cstring>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "utils/check.h"
#include "utils/posix.h"

namespace erukv::containers {
namespace {
// Moves `from` into `to`, which must be null, and leaves `from` null. A
// move-assignment would also free what `to` held, and GCC 15 on Linux
// x86_64 compiles it as a call to an out-of-line `reset`, 13 instructions
// per link.
void LinkInto(std::unique_ptr<ReplyChunk>& to,
              std::unique_ptr<ReplyChunk>& from) {
  to.swap(from);
}
}  // namespace

ReplyBuffer::ReplyBuffer(size_t buffer_size, size_t chunk_size)
    // NOLINTNEXTLINE(cppcoreguidelines-avoid-c-arrays): contiguous byte buffer
    : buffer_(new char[buffer_size]),
      buffer_capacity_(buffer_size),
      next_capacity_(buffer_size),
      chunk_size_(std::max<size_t>(chunk_size, 1)) {}

ReplyBuffer::~ReplyBuffer() {
  // Unlink iteratively so a long list cannot overflow the stack.
  while (reply_head_ != nullptr) {
    reply_head_ = std::move(reply_head_->next);
  }
}

size_t ReplyBuffer::Append(const char* s, size_t length) {
  if (length == 0) {
    return 0;
  }
  const size_t buffered = AppendToBuffer(s, length);
  if (buffered < length) {
    AppendToList(s + buffered, length - buffered);
  }
  pending_bytes_ += length;
  return length;
}

size_t ReplyBuffer::Append(std::string&& reply) {
  const size_t length = reply.size();
  if (length < kMinMovedReplySize) {
    return Append(reply.data(), length);
  }
  PushNode(ReplyChunk::CreateOwned(std::move(reply)));
  pending_bytes_ += length;
  return length;
}

size_t ReplyBuffer::Append(std::shared_ptr<const std::string> reply) {
  RS_CHECK(reply != nullptr);
  const size_t length = reply->size();
  if (length < kMinMovedReplySize) {
    return Append(reply->data(), length);
  }
  return AppendShared(std::move(reply));
}

size_t ReplyBuffer::AppendShared(std::shared_ptr<const std::string> reply) {
  RS_CHECK(reply != nullptr && !reply->empty());
  const size_t length = reply->size();
  PushNode(ReplyChunk::CreateShared(std::move(reply)));
  pending_bytes_ += length;
  return length;
}

size_t ReplyBuffer::AppendToBuffer(const char* s, size_t length) {
  // Preserve write order: once overflow nodes exist, new bytes must also go to
  // the list until earlier list data is drained.
  if (node_count_ != 0) {
    return 0;
  }
  if (buffer_ == nullptr) {
    buffer_capacity_ = next_capacity_;
    // NOLINTNEXTLINE(cppcoreguidelines-avoid-c-arrays): contiguous byte buffer
    buffer_.reset(new char[buffer_capacity_]);
  }
  const size_t nwritten = std::min(length, buffer_capacity_ - size_);
  std::memcpy(buffer_.get() + size_, s, nwritten);
  size_ += nwritten;
  return nwritten;
}

void ReplyBuffer::AppendToList(const char* s, size_t length) {
  if (reply_tail_ != nullptr && reply_tail_->Writable()) {
    const size_t nwritten =
        std::min(length, reply_tail_->capacity - reply_tail_->used);
    std::memcpy(reply_tail_->Data() + reply_tail_->used, s, nwritten);
    reply_tail_->used += nwritten;
    s += nwritten;
    length -= nwritten;
  }
  if (length > 0) {
    auto node = TakeChunk(length);
    std::memcpy(node->Data(), s, length);
    node->used = length;
    PushNode(std::move(node));
  }
}

std::unique_ptr<ReplyChunk> ReplyBuffer::TakeChunk(size_t length) {
  if (spare_ == nullptr || length > chunk_size_) {
    const bool follows_owned_reply =
        reply_tail_ != nullptr && !reply_tail_->Writable();
    return ReplyChunk::CreateWritable(
        std::max(length, follows_owned_reply
                             ? std::min(chunk_size_, kChunkSizeAfterOwnedReply)
                             : chunk_size_));
  }
  std::unique_ptr<ReplyChunk> chunk = std::move(spare_);
  LinkInto(spare_, chunk->next);
  --spare_count_;
  spare_taken_ = true;
  return chunk;
}

void ReplyBuffer::FillBlocks(std::vector<iovec>* const blocks) {
  RS_CHECK(blocks != nullptr);
  blocks->clear();
  // One writev takes no more, and walking the rest of a long list for each
  // try would make every write to a slow client cost its whole backlog.
  const size_t max_blocks = utils::MaxIovCount();
  blocks->reserve(std::min(node_count_ + (size_ > 0 ? 1 : 0), max_blocks));
  if (size_ > 0) {
    blocks->push_back({buffer_.get() + sent_, size_ - sent_});
  }
  size_t offset = size_ > 0 ? 0 : sent_;
  for (ReplyChunk* node = reply_head_.get();
       node != nullptr && blocks->size() < max_blocks;
       node = node->next.get()) {
    // NOLINTNEXTLINE(cppcoreguidelines-pro-type-const-cast): writev only reads
    char* const bytes = const_cast<char*>(node->Bytes());
    blocks->push_back({bytes + offset, node->used - offset});
    offset = 0;
  }
}

void ReplyBuffer::Consume(size_t nwritten) {
  pending_bytes_ -= std::min(nwritten, pending_bytes_);
  const size_t processed = ConsumeBuffer(nwritten);
  if (processed < nwritten) {
    ConsumeList(nwritten - processed);
  }
}

size_t ReplyBuffer::ConsumeBuffer(size_t nwritten) {
  if (size_ == 0) {
    return 0;
  }
  nwritten = std::min(nwritten, size_ - sent_);
  sent_ += nwritten;
  if (sent_ >= size_) {
    size_ = 0;
    sent_ = 0;
  }
  return nwritten;
}

void ReplyBuffer::ConsumeList(size_t nwritten) {
  while (nwritten > 0 && reply_head_ != nullptr) {
    RS_CHECK(sent_ <= reply_head_->used);
    const size_t remaining = reply_head_->used - sent_;
    if (nwritten < remaining) {
      sent_ += nwritten;
      break;
    }
    sent_ = 0;
    nwritten -= remaining;
    PopFront();
  }
}

void ReplyBuffer::ReleaseBuffer() {
  RS_CHECK(Empty());
  buffer_.reset();
  // At most kMaxSpareChunks are linked, so freeing them does not recurse far.
  spare_.reset();
  spare_count_ = 0;
  spare_taken_ = false;
}

void ReplyBuffer::Resize(size_t buffer_size, size_t chunk_size) {
  next_capacity_ = buffer_size;
  chunk_size_ = std::max<size_t>(chunk_size, 1);
  // Spare chunks have the old size. One in the list is freed once it is sent.
  spare_.reset();
  spare_count_ = 0;
  spare_taken_ = false;
  ReleaseOutgrownBuffer();
}

bool ReplyBuffer::ReleaseOutgrownBuffer() {
  if (buffer_capacity_ == next_capacity_ || buffer_ == nullptr || size_ > 0) {
    return false;
  }
  buffer_.reset();
  return true;
}

bool ReplyBuffer::ReleaseUnusedSpares() {
  if (std::exchange(spare_taken_, false) || spare_ == nullptr) {
    return false;
  }
  spare_.reset();
  spare_count_ = 0;
  return true;
}

void ReplyBuffer::PushNode(std::unique_ptr<ReplyChunk> node) {
  ++node_count_;
  reply_bytes_ += node->capacity;
  ReplyChunk* const chunk = node.get();
  if (reply_head_ == nullptr) {
    reply_head_ = std::move(node);
  } else {
    reply_tail_->next = std::move(node);
  }
  reply_tail_ = chunk;
}

void ReplyBuffer::PopFront() {
  std::unique_ptr<ReplyChunk> chunk = std::move(reply_head_);
  reply_bytes_ -= chunk->capacity;
  --node_count_;
  LinkInto(reply_head_, chunk->next);
  if (reply_head_ == nullptr) {
    reply_tail_ = nullptr;
  }
  const bool follows_owned_reply = head_follows_owned_reply_;
  head_follows_owned_reply_ = !chunk->Writable() && reply_head_ != nullptr;
  // Moved and shared chunks own their reply, and a larger writable chunk was
  // sized for one long reply: only default-sized storage is worth keeping,
  // and only when copied replies overflowed into it.
  if (spare_count_ < kMaxSpareChunks && chunk->Writable() &&
      chunk->capacity == chunk_size_ && !follows_owned_reply) {
    LinkInto(chunk->next, spare_);
    LinkInto(spare_, chunk);
    ++spare_count_;
  }
}
}  // namespace erukv::containers
