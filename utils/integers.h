#ifndef ERUKV_UTILS_INTEGERS_H_
#define ERUKV_UTILS_INTEGERS_H_

#include <cstdint>

namespace erukv::utils {
// How many decimal digits `value` has: 1 for 0 to 9, up to 20.
uint32_t Digits10(uint64_t value);
}  // namespace erukv::utils

#endif  // ERUKV_UTILS_INTEGERS_H_
