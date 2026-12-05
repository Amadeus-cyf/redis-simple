#ifndef REDIS_SIMPLE_UTILS_CRC64_H_
#define REDIS_SIMPLE_UTILS_CRC64_H_

#include <cstdint>
#include <string_view>

namespace redis_simple::utils {
// Extends `crc` over `data` with Redis' crc64 (CRC-64/Jones: polynomial
// 0xad93d23594c935a9 with bits reflected, initial value 0, no final XOR),
// which RDB files end with. Start from 0; "123456789" gives
// 0xe9c6d914c4b8d9ca.
//
// On CPUs that multiply without carries (PCLMULQDQ on x86_64, PMULL on
// arm64), 64 bytes or more are folded 16 at a time with those multiplies,
// which takes about a tenth of the instructions of the lookup tables used
// otherwise; both give the same CRC.
uint64_t Crc64(uint64_t crc, std::string_view data);

namespace crc64_internal {
// Crc64 with the lookup tables alone, as on a CPU without carry-less
// multiplies, so tests can check one way against the other.
uint64_t TableCrc64(uint64_t crc, std::string_view data);

// Whether Crc64 folds with carry-less multiplies on this machine: on
// x86_64, a CPU with PCLMULQDQ; on arm64, a build for a CPU with PMULL
// (macOS on Apple silicon), or Linux on a CPU with it.
bool FoldsWithCarrylessMultiply();
}  // namespace crc64_internal
}  // namespace redis_simple::utils

#endif  // REDIS_SIMPLE_UTILS_CRC64_H_
