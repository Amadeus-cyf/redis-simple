#ifndef ERUKV_DATA_TYPES_ZSET_ZSET_ENTRY_H_
#define ERUKV_DATA_TYPES_ZSET_ZSET_ENTRY_H_

#include <string>
#include <string_view>

namespace erukv::data_types {
// A sorted set member and its score, owning a copy of the member.
struct ZSetEntry {
  ZSetEntry() = default;
  ZSetEntry(const std::string& member, double score)
      : member(member), score(score) {}
  ZSetEntry(std::string_view member, double score)
      : member(member.data(), member.size()), score(score) {}
  std::string member;
  double score{};
};
}  // namespace erukv::data_types

#endif  // ERUKV_DATA_TYPES_ZSET_ZSET_ENTRY_H_
