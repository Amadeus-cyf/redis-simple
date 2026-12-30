#ifndef ERUKV_CONTAINERS_HANDLE_SET_H_
#define ERUKV_CONTAINERS_HANDLE_SET_H_

#include <algorithm>
#include <bit>
#include <concepts>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <type_traits>
#include <utility>

#include "containers/dict.h"
#include "utils/check.h"

namespace erukv::containers {
// A set of handles to objects stored elsewhere, such as Dict::EntryRef. A
// handle is one pointer wide and its default value means "none"; the set
// keeps each handle in an 8-byte slot of an open-addressed table and
// allocates nothing per member. The database's TTL index is one, as Redis'
// expires dict stores a pointer to each key's object in the bucket itself.
//
// Looking a handle up compares slots and never reads what it refers to.
// `Hash` is called only to place a handle: when it is inserted or deleted,
// and when a table is rebuilt.
//
// A table is rebuilt into a new one when it fills up or empties. The call
// that starts a rebuild allocates the new, zeroed table; members then move a
// few slots per insert or delete, so no single call moves every member. A
// table kept at most three-quarters full costs a member 11 to 21 bytes, and
// more while both tables are alive.
//
// Like Dict, the set follows the process-wide resize policy: it does not
// shrink while a forked child shares its pages. It still grows then, since
// an open-addressed table cannot hold more members than it has slots.
template <typename Handle, typename Hash>
class HandleSet {
  static_assert(std::is_trivially_copyable_v<Handle> &&
                    sizeof(Handle) == sizeof(uintptr_t),
                "a handle must be a trivially copyable pointer wrapper");
  static_assert(std::copy_constructible<Hash> &&
                    std::is_invocable_r_v<size_t, const Hash&, const Handle&>,
                "Hash must map a handle to a size_t hash");

 public:
  HandleSet() = default;
  HandleSet(const HandleSet&) = delete;
  HandleSet& operator=(const HandleSet&) = delete;
  // Returns false, changing nothing, if `handle` is already a member. The
  // handle must not be the default one.
  bool Insert(Handle handle);
  // Returns whether `handle` was a member.
  bool Delete(Handle handle);
  bool Contains(Handle handle) const;
  size_t Size() const { return main_.used + old_.used; }
  void Clear();
  // Makes room for `members` members, so that inserting up to that many
  // does not rebuild the table again.
  void Reserve(size_t members);
  // Starts the shrink that Delete holds back while resizing is avoided.
  void ShrinkIfNeeded();
  bool IsRebuilding() const { return old_.capacity != 0; }
  // Moves up to `max_slots` slots of a rebuild under way, for a caller with
  // idle time to spend. Returns whether the rebuild is still under way.
  bool RebuildSome(size_t max_slots);
  // Calls `visitor(handle)` for the members at one table position and
  // returns the next cursor, or nullopt after the last position. A sweep
  // from cursor 0 visits every member that stays in the set throughout,
  // unless a table is being rebuilt meanwhile: then a member may be visited
  // twice or not at all. The visitor must not change the set.
  template <typename Visitor>
  std::optional<size_t> Scan(size_t cursor, Visitor&& visitor) const;
  // Calls `visitor(handle)` once for each member, also while a table is being
  // rebuilt. The visitor must not change the set.
  template <typename Visitor>
  void ForEach(Visitor&& visitor) const;

 private:
  // A slot holds a handle's bits, kEmpty, or kDeleted. No handle has kDeleted's
  // bits, since the objects handles point to are aligned.
  static constexpr uintptr_t kEmpty = 0;
  static constexpr uintptr_t kDeleted = 1;
  static constexpr size_t kInitialCapacity = 16;
  static constexpr size_t kSlotsMovedPerCall = 16;

  struct Table {
    std::unique_ptr<uintptr_t[]> slots;
    // Zero or a power of two.
    size_t capacity{};
    size_t used{};
    // Deleted slots still count against the table's capacity until it is
    // rebuilt, because a search has to walk past them.
    size_t deleted{};
  };

  static uintptr_t Bits(Handle handle) {
    return std::bit_cast<uintptr_t>(handle);
  }
  static bool Holds(uintptr_t slot) { return slot > kDeleted; }
  // The slot holding `bits`, or null. Probes linearly from the slot the
  // hash names until an empty one.
  static uintptr_t* Find(const Table& table, uintptr_t bits, size_t hash);
  // Stores a handle that is not in `table`, which must have an empty slot
  // to spare.
  static void Place(Table* table, uintptr_t bits, size_t hash);
  static bool Fits(size_t members, size_t capacity) {
    // Three quarters full is where linear probing starts to slow down.
    return members * 4 <= capacity * 3;
  }
  // Makes main_ a new table sized for `members` members and starts moving
  // the current ones into it from old_.
  void StartRebuild(size_t members);
  void MoveSome(size_t max_slots);
  void MoveOldSlot(size_t index);

  // Receives every insert.
  Table main_;
  // The table being emptied into main_ while a rebuild runs.
  Table old_;
  // Slots of old_ before this index have been moved.
  size_t move_index_{};
  [[no_unique_address]] Hash hash_{};
};

template <typename Handle, typename Hash>
uintptr_t* HandleSet<Handle, Hash>::Find(const Table& table, uintptr_t bits,
                                         size_t hash) {
  if (table.capacity == 0) {
    return nullptr;
  }
  const size_t mask = table.capacity - 1;
  for (size_t index = hash & mask;; index = (index + 1) & mask) {
    uintptr_t* const slot = &table.slots[index];
    if (*slot == bits) {
      return slot;
    }
    if (*slot == kEmpty) {
      return nullptr;
    }
  }
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::Place(Table* table, uintptr_t bits, size_t hash) {
  const size_t mask = table->capacity - 1;
  size_t index = hash & mask;
  while (Holds(table->slots[index])) {
    index = (index + 1) & mask;
  }
  if (table->slots[index] == kDeleted) {
    --table->deleted;
  }
  table->slots[index] = bits;
  ++table->used;
}

template <typename Handle, typename Hash>
bool HandleSet<Handle, Hash>::Insert(Handle handle) {
  const uintptr_t bits = Bits(handle);
  RS_CHECK(Holds(bits));
  const size_t hash = hash_(handle);
  MoveSome(kSlotsMovedPerCall);
  if (Find(main_, bits, hash) != nullptr || Find(old_, bits, hash) != nullptr) {
    return false;
  }
  // Every member ends up in main_, so its load counts those still in old_.
  if (!Fits(Size() + main_.deleted + 1, main_.capacity)) {
    // A rebuild normally finishes long before main_ fills again; if it has
    // not, finish it now, since only one can run at a time.
    MoveSome(old_.capacity);
    StartRebuild(Size());
  }
  Place(&main_, bits, hash);
  return true;
}

template <typename Handle, typename Hash>
bool HandleSet<Handle, Hash>::Delete(Handle handle) {
  const uintptr_t bits = Bits(handle);
  const size_t hash = hash_(handle);
  MoveSome(kSlotsMovedPerCall);
  if (uintptr_t* const slot = Find(main_, bits, hash)) {
    *slot = kDeleted;
    --main_.used;
    ++main_.deleted;
  } else if (uintptr_t* const old_slot = Find(old_, bits, hash)) {
    *old_slot = kDeleted;
    --old_.used;
  } else {
    return false;
  }
  ShrinkIfNeeded();
  return true;
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::Reserve(size_t members) {
  if (Fits(members + main_.deleted, main_.capacity)) {
    return;
  }
  MoveSome(old_.capacity);
  StartRebuild(members);
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::ShrinkIfNeeded() {
  // A table left mostly empty makes a scan walk long runs of empty slots.
  if (!IsRebuilding() && main_.capacity > kInitialCapacity &&
      Size() * 8 < main_.capacity &&
      CurrentDictResizePolicy() == DictResizePolicy::kEnabled) {
    StartRebuild(Size());
  }
}

template <typename Handle, typename Hash>
bool HandleSet<Handle, Hash>::RebuildSome(size_t max_slots) {
  MoveSome(max_slots);
  return IsRebuilding();
}

template <typename Handle, typename Hash>
bool HandleSet<Handle, Hash>::Contains(Handle handle) const {
  const uintptr_t bits = Bits(handle);
  const size_t hash = hash_(handle);
  return Find(main_, bits, hash) != nullptr ||
         Find(old_, bits, hash) != nullptr;
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::Clear() {
  main_ = Table();
  old_ = Table();
  move_index_ = 0;
}

template <typename Handle, typename Hash>
template <typename Visitor>
std::optional<size_t> HandleSet<Handle, Hash>::Scan(size_t cursor,
                                                    Visitor&& visitor) const {
  for (const Table* const table : {&main_, &old_}) {
    if (cursor < table->capacity && Holds(table->slots[cursor])) {
      visitor(std::bit_cast<Handle>(table->slots[cursor]));
    }
  }
  const size_t next = cursor + 1;
  if (next < std::max(main_.capacity, old_.capacity)) {
    return next;
  }
  return std::nullopt;
}

template <typename Handle, typename Hash>
template <typename Visitor>
void HandleSet<Handle, Hash>::ForEach(Visitor&& visitor) const {
  for (const Table* const table : {&main_, &old_}) {
    const uintptr_t* const slots = table->slots.get();
    for (size_t index = 0; index < table->capacity; ++index) {
      // A member that has moved to main_ left a deleted slot in old_.
      if (const uintptr_t slot = slots[index]; Holds(slot)) {
        visitor(std::bit_cast<Handle>(slot));
      }
    }
  }
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::StartRebuild(size_t members) {
  // Half full at most once `members` members are in. At least a quarter of
  // the old capacity, so that main_ cannot fill up before the old table,
  // emptied kSlotsMovedPerCall slots at a time, is done.
  const size_t capacity = std::max(
      {kInitialCapacity, std::bit_ceil(2 * (members + 1)), main_.capacity / 4});
  old_ = std::exchange(main_,
                       Table{.slots = std::make_unique<uintptr_t[]>(capacity),
                             .capacity = capacity});
  move_index_ = 0;
  if (old_.used == 0) {
    old_ = Table();
  }
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::MoveSome(size_t max_slots) {
  if (!IsRebuilding()) {
    return;
  }
  const size_t end = std::min(old_.capacity, move_index_ + max_slots);
  for (; move_index_ < end; ++move_index_) {
    MoveOldSlot(move_index_);
  }
  if (old_.used == 0) {
    old_ = Table();
    move_index_ = 0;
  }
}

template <typename Handle, typename Hash>
void HandleSet<Handle, Hash>::MoveOldSlot(size_t index) {
  const uintptr_t bits = old_.slots[index];
  if (!Holds(bits)) {
    return;
  }
  // The slot is marked deleted rather than emptied, so searches for members
  // still in old_ keep walking past it.
  old_.slots[index] = kDeleted;
  --old_.used;
  Place(&main_, bits, hash_(std::bit_cast<Handle>(bits)));
}
}  // namespace erukv::containers

#endif  // ERUKV_CONTAINERS_HANDLE_SET_H_
