#ifndef ERUKV_UTILS_TIME_H_
#define ERUKV_UTILS_TIME_H_

#include <chrono>
#include <cstdint>

namespace erukv::utils {
inline constexpr int64_t kMillisecondsPerSecond = 1000;
inline constexpr int64_t kNanosecondsPerMillisecond = 1'000'000;

// Wall-clock Unix time, for key expiration that must survive restarts.
inline int64_t NowInMilliseconds() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

// Monotonic time, for timers and budgets that must not jump with the clock.
inline int64_t MonotonicMilliseconds() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

inline int64_t MonotonicMicroseconds() {
  return std::chrono::duration_cast<std::chrono::microseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}
}  // namespace erukv::utils

#endif  // ERUKV_UTILS_TIME_H_
