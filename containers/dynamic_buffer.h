#ifndef REDIS_SIMPLE_CONTAINERS_DYNAMIC_BUFFER_H_
#define REDIS_SIMPLE_CONTAINERS_DYNAMIC_BUFFER_H_

#include <algorithm>
#include <cstddef>
#include <memory>
#include <optional>
#include <string>
#include <string_view>

namespace redis_simple::containers {
// A growable byte buffer that is written at the end and read from the
// front, such as a client's query buffer.
class DynamicBuffer {
 public:
  DynamicBuffer();
  size_t Capacity() const { return capacity_; }
  size_t Size() const { return size_; }
  size_t Consumed() const { return processed_; }
  void Consume(size_t processed) {
    processed_ += std::min(processed, UnreadSize());
  }
  void Append(const char* buffer, size_t n);
  // Returns writable space for at least `n` bytes after Size(). Call Commit()
  // with the number of bytes actually written there.
  char* WritableTail(size_t n);
  void Commit(size_t n);
  // Moves the unread bytes to the front, making room after them, and
  // releases a large buffer once nothing in it is unread.
  void Compact();
  // Frees the storage of a buffer with nothing unread. The next write
  // allocates it again.
  void Release();
  // Consumes the next line and returns it without its "\n" or "\r\n", or
  // nullopt if no whole line is unread. The view is valid until the next
  // write or Compact(). ReadLine returns a copy, empty if there is no line.
  std::optional<std::string_view> ReadLineView();
  std::string ReadLine();
  std::string_view View() const {
    return std::string_view(buffer_.get() + processed_, UnreadSize());
  }
  std::string ToString() const { return std::string(View()); }
  bool Empty() const { return processed_ == size_; }
  void Clear();
  ~DynamicBuffer() = default;

 private:
  size_t UnreadSize() const { return size_ - processed_; }
  // Runs before every read of a client's socket, where there is nearly always
  // room, so only the check is inlined: with link-time optimization GCC left
  // the whole function out of line once mimalloc's own code changed.
  [[gnu::always_inline]] void Reserve(size_t n) {
    if (capacity_ - size_ < n) {
      MakeRoom(n);
    }
  }
  [[gnu::noinline]] void MakeRoom(size_t n);
  void MoveUnreadToFront();
  void Resize(size_t n);
  std::unique_ptr<char[]> buffer_;
  size_t capacity_;
  size_t size_;
  size_t processed_;
};
}  // namespace redis_simple::containers

#endif  // REDIS_SIMPLE_CONTAINERS_DYNAMIC_BUFFER_H_
