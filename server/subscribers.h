#ifndef ERUKV_SERVER_SUBSCRIBERS_H_
#define ERUKV_SERVER_SUBSCRIBERS_H_

#include <bit>
#include <cstddef>
#include <cstdint>
#include <string>
#include <utility>

#include "containers/dict.h"
#include "containers/handle_set.h"

namespace erukv {
class Client;

// Places a handle in a HandleSet by the address it holds, without reading
// what is there. Allocated objects are aligned, so the low bits, which pick
// the slot, come from the middle of a product that every bit reaches.
struct AddressHash {
  template <typename Handle>
  size_t operator()(const Handle& handle) const {
    constexpr uint64_t kGoldenRatio = 0x9E3779B97F4A7C15;
    return (uint64_t{std::bit_cast<uintptr_t>(handle)} * kGoldenRatio) >> 32;
  }
};

// The clients subscribed to one channel, in one word. Most channels have one
// client, which the word then points to. From the second on it points to a set
// of them, so that one of many leaves without a search.
class Subscribers {
 public:
  Subscribers() = default;
  Subscribers(const Subscribers&) = delete;
  Subscribers& operator=(const Subscribers&) = delete;
  Subscribers(Subscribers&&) = delete;
  Subscribers& operator=(Subscribers&&) = delete;
  ~Subscribers() {
    if (HoldsSet()) {
      delete Set();
    }
  }

  // The client must not be one of them yet.
  void Add(Client* client);
  // The client must be one of them.
  void Remove(Client* client);
  // Makes the set's table fit its clients, for a caller about to walk it all.
  // Clients that left while a forked child ran did not shrink it, and the
  // next ones that come or leave move only a few of its slots each.
  void Compact();
  [[nodiscard]] bool Empty() const { return word_ == 0; }
  [[nodiscard]] size_t Size() const {
    return HoldsSet() ? Set()->Size() : static_cast<size_t>(!Empty());
  }
  // Calls `visitor(client)` for each. It must not add or remove any.
  template <typename Visitor>
  void ForEach(Visitor&& visitor) const {
    if (HoldsSet()) {
      Set()->ForEach(std::forward<Visitor>(visitor));
    } else if (!Empty()) {
      visitor(std::bit_cast<Client*>(word_));
    }
  }

 private:
  // Lets tests see how large the set's table is.
  friend class SubscribersPeer;
  using ClientSet = containers::HandleSet<Client*, AddressHash>;
  // Set in the word when it points to a set. Both kinds of object are
  // aligned, so no address has this bit.
  static constexpr uintptr_t kSetBit = 1;

  [[nodiscard]] bool HoldsSet() const { return (word_ & kSetBit) != 0; }
  [[nodiscard]] ClientSet* Set() const {
    return std::bit_cast<ClientSet*>(word_ - kSetBit);
  }

  uintptr_t word_{0};
};

// The channels that have subscribers, by name.
using ChannelDict = containers::Dict<std::string, Subscribers>;
// One client's channels, as handles to their entries in the ChannelDict, so
// that the name is stored once and leaving needs no lookup of it.
using ChannelSet = containers::HandleSet<ChannelDict::EntryRef, AddressHash>;
}  // namespace erukv

#endif  // ERUKV_SERVER_SUBSCRIBERS_H_
