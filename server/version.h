#ifndef ERUKV_SERVER_VERSION_H_
#define ERUKV_SERVER_VERSION_H_

#include <string_view>

namespace erukv {
// The version HELLO reports, and RDB files record as "redis-ver".
inline constexpr std::string_view kServerVersion = "0.1.0";
}  // namespace erukv

#endif  // ERUKV_SERVER_VERSION_H_
