#ifndef REDIS_SIMPLE_SERVER_COMMANDS_LOOKUP_H_
#define REDIS_SIMPLE_SERVER_COMMANDS_LOOKUP_H_

#include <string_view>

#include "server/db/db.h"
#include "server/db/redis_object.h"
#include "utils/check.h"

namespace redis_simple::commands {
// Result of looking up a key that must hold one object type. `object` is null
// when the key is missing or holds another type; `wrong_type` tells which.
template <typename Object>
struct TypedLookup {
  Object* object{nullptr};
  bool wrong_type{false};
};

// Always inlined, as most commands start with one of these: with link-time
// optimization GCC decides afresh at each link whether to, and a change
// elsewhere in the program can flip it. When it stopped, each lookup paid
// a call with its own stack frame and a stack protector check, and GET took
// 3% more instructions on arm64 in the measurement builds, whose seed code
// alone flipped it.
[[gnu::always_inline]] inline TypedLookup<const db::RedisObject> LookupTyped(
    db::RedisDb* const db, std::string_view key,
    db::RedisObject::ObjectType type) {
  // The first lookup drops the key if it has expired, so the second sees
  // only a live value.
  db->LookupKey(key);
  const db::RedisObject* const object = db->LookupKey(key);
  if (object == nullptr) {
    return {};
  }
  if (object->Type() != type) {
    return {nullptr, true};
  }
  return {object, false};
}

[[gnu::always_inline]] inline TypedLookup<db::RedisObject> MutableLookupTyped(
    db::RedisDb* const db, std::string_view key,
    db::RedisObject::ObjectType type) {
  db::RedisObject* const object = db->MutableLookupKey(key);
  if (object == nullptr) {
    return {};
  }
  if (object->Type() != type) {
    return {nullptr, true};
  }
  return {object, false};
}

// Result of a lookup that may create the key. From LookupOrCreateTyped,
// `object` is null only when the key holds another type.
struct CreatingLookup {
  db::RedisObject* object{nullptr};
  bool created{false};
  bool wrong_type{false};
};

// MutableLookupTyped that adds a missing key, hashing the key and probing
// the keyspace once for both (RedisDb::FindOrCreateKey). A created key holds
// an empty string: the caller stores its value of `type` before returning.
inline CreatingLookup LookupOrCreateTyped(db::RedisDb* const db,
                                          std::string_view key,
                                          db::RedisObject::ObjectType type) {
  const db::RedisDb::KeySlot slot = db->FindOrCreateKey(key);
  db::RedisObject* const object = slot.Object();
  RS_CHECK(object != nullptr);
  if (slot.Created()) {
    return {.object = object, .created = true};
  }
  if (object->Type() != type) {
    return {.wrong_type = true};
  }
  return {.object = object};
}
}  // namespace redis_simple::commands

#endif  // REDIS_SIMPLE_SERVER_COMMANDS_LOOKUP_H_
