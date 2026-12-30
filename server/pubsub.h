#ifndef ERUKV_SERVER_PUBSUB_H_
#define ERUKV_SERVER_PUBSUB_H_

#include <array>
#include <cstddef>
#include <memory>
#include <string>
#include <string_view>

#include "server/output_buffer_limits.h"
#include "server/reply.h"
#include "server/subscribers.h"

namespace erukv {
class Client;

// Which clients are subscribed to which channels, as Redis' pubsub.c keeps it:
// a map from each channel to its clients, and for each client the set of its
// channels (PushState::channels). It sends subscribers their confirmations and
// messages, byte for byte as Redis encodes them. Nothing is stored for a
// channel without subscribers.
//
// Main thread only, and so far only for clients whose output that thread
// writes. It must outlive the clients, and a client must leave with
// RemoveClient before it is freed.
class PubSub {
 public:
  // `limits` bound a client's output while it is subscribed.
  explicit PubSub(const OutputBufferLimits& limits = kSubscriberOutputLimits);
  PubSub(const PubSub&) = delete;
  PubSub& operator=(const PubSub&) = delete;
  PubSub(PubSub&&) = delete;
  PubSub& operator=(PubSub&&) = delete;
  ~PubSub() = default;

  // Each confirms with the channel's name and how many channels the client is
  // subscribed to then, also when nothing changed.
  void Subscribe(Client* client, std::string_view channel);
  void Unsubscribe(Client* client, std::string_view channel);
  // Leaves every channel, with a confirmation for each, or one with a null
  // name if there is none.
  void UnsubscribeAll(Client* client);
  // The same without confirmations, for a client that is closed or reset.
  void RemoveClient(Client* client);
  // Appends the message to the output of each of the channel's clients and
  // returns how many there are, as PUBLISH replies. That includes a client
  // about to close, which gets nothing: one whose output passes its limit
  // here, or that has the reply that ends its connection.
  size_t Publish(std::string_view channel, std::string_view message);

  // The channels with at least one subscriber.
  [[nodiscard]] size_t ChannelCount() const { return channels_->Size(); }

  // What comes before the channel's name in what a subscriber gets: the header
  // of an array, or in RESP3 of a push, which a client can tell from the reply
  // to a command, and the kind.
  struct Heading {
    std::string_view resp2;
    std::string_view resp3;

    [[nodiscard]] std::string_view For(reply::ProtocolVersion protocol) const {
      return protocol == reply::ProtocolVersion::kResp2 ? resp2 : resp3;
    }
  };

 private:
  void Confirm(Client* client, const Heading& heading, std::string_view channel,
               size_t channel_count);
  void Leave(Client* client, ChannelDict::EntryRef channel);

  OutputBufferLimits limits_;
  std::unique_ptr<ChannelDict> channels_{ChannelDict::Create()};
  // Storage for the next small message, one for each protocol version, so that
  // publishing one allocates nothing. Confirmations use the first.
  std::array<std::string, 2> spare_texts_;
};
}  // namespace erukv

#endif  // ERUKV_SERVER_PUBSUB_H_
