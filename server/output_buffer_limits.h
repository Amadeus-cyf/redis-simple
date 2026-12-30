#ifndef ERUKV_SERVER_OUTPUT_BUFFER_LIMITS_H_
#define ERUKV_SERVER_OUTPUT_BUFFER_LIMITS_H_

#include <cstddef>

namespace erukv {
// Bounds on a client's unsent reply bytes. The server stops reading from a
// client with `soft_bytes` pending (0 turns that off) and reads again once
// at most `resume_bytes` are left. A reply that would take the pending bytes
// past `hard_bytes` is dropped, and the client is closed.
struct OutputBufferLimits {
  size_t resume_bytes{size_t{4} * 1024 * 1024};
  size_t soft_bytes{size_t{8} * 1024 * 1024};
  size_t hard_bytes{size_t{64} * 1024 * 1024};
};

// A subscriber's, whose output grows without its own doing: Redis' hard limit
// for its `pubsub` class. Its reads never pause, or it could not unsubscribe.
inline constexpr OutputBufferLimits kSubscriberOutputLimits{
    .soft_bytes = 0, .hard_bytes = size_t{32} * 1024 * 1024};
}  // namespace erukv

#endif  // ERUKV_SERVER_OUTPUT_BUFFER_LIMITS_H_
