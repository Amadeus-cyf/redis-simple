#ifndef ERUKV_SERVER_PUSH_STATE_H_
#define ERUKV_SERVER_PUSH_STATE_H_

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <string_view>
#include <utility>

#include "server/output_buffer_limits.h"
#include "server/subscribers.h"

namespace erukv {
class Client;
class IoThread;

// Bytes that go to one or more clients, such as a message encoded for one
// protocol version. They never change, so a frame of kMinSharedBytes or more
// is one string that every client's output refers to, and a smaller one,
// which is cheaper to copy than to refer to, is copied into each.
class Frame {
 public:
  static constexpr size_t kMinSharedBytes = 1024;

  explicit Frame(std::string bytes) : id_(NextId()) {
    if (bytes.size() >= kMinSharedBytes) {
      shared_ = std::make_shared<const std::string>(std::move(bytes));
    } else {
      text_ = std::move(bytes);
    }
  }

  // Different for each frame made, and never 0, so a queue recognizes a
  // frame it holds already.
  [[nodiscard]] uint64_t Id() const { return id_; }
  [[nodiscard]] std::string_view Bytes() const {
    return shared_ != nullptr ? *shared_ : text_;
  }
  // Null for a frame that is copied.
  [[nodiscard]] const std::shared_ptr<const std::string>& Shared() const {
    return shared_;
  }
  // Gives up the bytes of a frame that is copied, and nothing of a shared one,
  // for their storage to hold another frame's.
  [[nodiscard]] std::string TakeText() && { return std::move(text_); }

 private:
  static uint64_t NextId() {
    static std::atomic<uint64_t> next_id{1};
    return next_id.fetch_add(1, std::memory_order_relaxed);
  }

  uint64_t id_;
  std::string text_;
  std::shared_ptr<const std::string> shared_;
};

// What a client holds from its first subscription until it is freed. While
// it is subscribed, two threads use the client at once, each its own fields:
// the main thread runs its commands and queues output for it, and its output
// side, the I/O thread that owns its socket, writes that output.
struct PushState {
  // More unsent output than this makes a client lag, so that a publisher can
  // wait for it.
  static constexpr size_t kLagBytes = size_t{4} * 1024 * 1024;
  // The sizes of a subscriber's output buffer and of the chunks after it,
  // instead of ReplyBuffer's 16 KiB each. Messages are mostly small, and a
  // server can have many clients that only wait for them.
  static constexpr size_t kBufferBytes = 1024;
  static constexpr size_t kChunkBytes = size_t{4} * 1024;

  explicit PushState(Client* owner) : client(owner) {}

  // Bytes allocated for `replies`: none while they fit into the string itself.
  [[nodiscard]] size_t ReplyCapacity() const {
    const size_t capacity = replies.capacity();
    return capacity > std::string().capacity() ? capacity : 0;
  }

  // Main thread. Whether the client's replies go to `replies`, which its I/O
  // thread gets as an entry of its queue, instead of the output buffer. The
  // I/O thread reads it only while it holds the client.
  bool redirected{false};
  // The redirect ends once the requests of this read have run.
  bool redirect_ends{false};
  // Its output passed the hard limit, so it closes without the rest.
  bool overflowed{false};
  IoThread* io_thread{nullptr};
  // Its own replies to the requests of this read, until they are queued. Empty
  // when the client goes back to the I/O thread, which frees the storage of an
  // idle client while it holds it (Client::ReleaseIdleBuffers).
  std::string replies;
  // The bytes of its own replies in the requests of this read.
  size_t reply_bytes{0};
  // The channels it is subscribed to, which only PubSub changes.
  ChannelSet channels;
  // While there are any, the limits its output had before.
  OutputBufferLimits other_limits;

  // Output side. The client never changes.
  Client* const client;
  // The OutputList's links, and whether the client is in it.
  PushState* previous{nullptr};
  PushState* next{nullptr};
  bool listed{false};
  // What its listed output costs in memory, until a write tries to send it.
  size_t untried_bytes{0};
  // Whether output comes as entries, so that this side writes it also while
  // the main thread holds the client.
  bool takes_entries{false};
  // The connection failed or closed, so later entries are dropped.
  bool closed{false};

  // Whether more than kLagBytes are unsent. Only the output side sets it.
  std::atomic<bool> lagging{false};
};

// The clients of one output side that got output since they were last written
// to, in the order it came. Links in the PushStates form the list, so it
// needs no storage, holds a client once, and lets one leave without a search.
class OutputList {
 public:
  [[nodiscard]] bool Empty() const { return head_ == nullptr; }
  [[nodiscard]] PushState* Front() const { return head_; }
  // What the listed clients' new output costs in memory.
  [[nodiscard]] size_t UntriedBytes() const { return untried_bytes_; }
  // Lists the client unless it is listed, and counts `bytes` of new output.
  void Add(PushState* const push, size_t bytes) {
    push->untried_bytes += bytes;
    untried_bytes_ += bytes;
    if (push->listed) {
      return;
    }
    push->listed = true;
    push->previous = tail_;
    push->next = nullptr;
    (tail_ != nullptr ? tail_->next : head_) = push;
    tail_ = push;
  }
  // Does nothing for a client that is not listed.
  void Remove(PushState* const push) {
    if (!push->listed) {
      return;
    }
    push->listed = false;
    untried_bytes_ -= std::exchange(push->untried_bytes, 0);
    (push->previous != nullptr ? push->previous->next : head_) = push->next;
    (push->next != nullptr ? push->next->previous : tail_) = push->previous;
  }

 private:
  PushState* head_{nullptr};
  PushState* tail_{nullptr};
  size_t untried_bytes_{0};
};
}  // namespace erukv

#endif  // ERUKV_SERVER_PUSH_STATE_H_
