#include "server/pubsub.h"

#include <array>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <utility>

#include "server/client.h"
#include "server/push_state.h"
#include "server/reply.h"
#include "server/subscribers.h"

namespace erukv {
namespace {
using Heading = PubSub::Heading;
constexpr Heading kSubscribed{.resp2 = "*3\r\n$9\r\nsubscribe\r\n",
                              .resp3 = ">3\r\n$9\r\nsubscribe\r\n"};
constexpr Heading kUnsubscribed{.resp2 = "*3\r\n$11\r\nunsubscribe\r\n",
                                .resp3 = ">3\r\n$11\r\nunsubscribe\r\n"};
constexpr Heading kMessage{.resp2 = "*3\r\n$7\r\nmessage\r\n",
                           .resp3 = ">3\r\n$7\r\nmessage\r\n"};

// One message, encoded for a protocol version when the first client that
// speaks it comes, and then the same frame for all of them.
class MessageFrames {
 public:
  MessageFrames(std::string_view channel, std::string_view message,
                std::array<std::string, 2>* const spare_texts)
      : channel_(channel), message_(message), spare_texts_(spare_texts) {}
  MessageFrames(const MessageFrames&) = delete;
  MessageFrames& operator=(const MessageFrames&) = delete;
  MessageFrames(MessageFrames&&) = delete;
  MessageFrames& operator=(MessageFrames&&) = delete;
  ~MessageFrames() {
    for (size_t index = 0; index < frames_.size(); ++index) {
      if (std::optional<Frame>& frame = frames_[index];
          frame.has_value() && IsSmall()) {
        (*spare_texts_)[index] = std::move(*frame).TakeText();
      }
    }
  }

  const Frame& For(reply::ProtocolVersion protocol) {
    const size_t index = protocol == reply::ProtocolVersion::kResp2 ? 0 : 1;
    std::optional<Frame>& frame = frames_[index];
    return frame.has_value() ? *frame : frame.emplace(Encode(protocol, index));
  }

 private:
  // Whether the message is encoded into a spare text. A little below the size
  // from which a frame is shared, it still is, and takes the text along.
  [[nodiscard]] bool IsSmall() const {
    return channel_.size() + message_.size() < Frame::kMinSharedBytes;
  }
  [[gnu::noinline]] std::string Encode(reply::ProtocolVersion protocol,
                                       size_t index) {
    std::string text;
    if (IsSmall()) {
      text.swap((*spare_texts_)[index]);
      text.clear();
    }
    text.reserve(kMessage.resp2.size() + channel_.size() + message_.size() +
                 (2 * reply::kBulkStringHeaderCapacity));
    text.append(kMessage.For(protocol));
    reply::AppendBulkString(channel_, &text);
    reply::AppendBulkString(message_, &text);
    return text;
  }

  std::string_view channel_;
  std::string_view message_;
  std::array<std::string, 2>* spare_texts_;
  std::array<std::optional<Frame>, 2> frames_;
};
}  // namespace

void Subscribers::Add(Client* const client) {
  if (Empty()) {
    word_ = std::bit_cast<uintptr_t>(client);
    return;
  }
  if (!HoldsSet()) {
    auto* const set = new ClientSet;
    set->Insert(std::bit_cast<Client*>(word_));
    word_ = std::bit_cast<uintptr_t>(set) + kSetBit;
  }
  Set()->Insert(client);
}

void Subscribers::Remove(Client* const client) {
  if (!HoldsSet()) {
    word_ = 0;
    return;
  }
  ClientSet* const set = Set();
  set->Delete(client);
  if (set->Size() == 1) {
    set->ForEach(
        [this](Client* const last) { word_ = std::bit_cast<uintptr_t>(last); });
    delete set;
  }
}

void Subscribers::Compact() {
  if (!HoldsSet()) {
    return;
  }
  constexpr size_t kSlotsPerStep = 1024;
  ClientSet* const set = Set();
  set->ShrinkIfNeeded();
  while (set->RebuildSome(kSlotsPerStep)) {
  }
}

PubSub::PubSub(const OutputBufferLimits& limits) : limits_(limits) {}

void PubSub::Subscribe(Client* const client, std::string_view channel) {
  ChannelSet& channels = client->EnsurePush()->channels;
  if (channels.Size() == 0) {
    client->StartPushes(limits_);
  }
  const ChannelDict::InsertResult found = channels_->FindOrInsertEntry(channel);
  if (channels.Insert(found.entry)) {
    found.value->Add(client);
  }
  Confirm(client, kSubscribed, channel, channels.Size());
}

void PubSub::Unsubscribe(Client* const client, std::string_view channel) {
  PushState* const push = client->Push();
  size_t channel_count = 0;
  if (push != nullptr) {
    ChannelSet& channels = push->channels;
    const ChannelDict::EntryRef entry = channels_->FindEntryRef(channel);
    if (entry && channels.Delete(entry)) {
      Leave(client, entry);
      if (channels.Size() == 0) {
        client->EndPushes();
      }
    }
    channel_count = channels.Size();
  }
  Confirm(client, kUnsubscribed, channel, channel_count);
}

void PubSub::UnsubscribeAll(Client* const client) {
  PushState* const push = client->Push();
  if (push == nullptr || push->channels.Size() == 0) {
    client->AddReply(kUnsubscribed.For(client->Protocol()));
    client->AddReply(reply::NullView(client->Protocol()));
    client->AddIntegerReply(0);
    return;
  }
  size_t left = push->channels.Size();
  push->channels.ForEach([&](ChannelDict::EntryRef channel) {
    // Before the client leaves, which may free the name.
    Confirm(client, kUnsubscribed, channel.Key(), --left);
    Leave(client, channel);
  });
  push->channels.Clear();
  client->EndPushes();
}

void PubSub::RemoveClient(Client* const client) {
  PushState* const push = client->Push();
  if (push == nullptr || push->channels.Size() == 0) {
    return;
  }
  push->channels.ForEach([this, client](ChannelDict::EntryRef channel) {
    Leave(client, channel);
  });
  push->channels.Clear();
  client->EndPushes();
}

size_t PubSub::Publish(std::string_view channel, std::string_view message) {
  Subscribers* const subscribers = channels_->FindValue(channel);
  if (subscribers == nullptr) {
    return 0;
  }
  // No more work than walking the larger table once, as every message would.
  subscribers->Compact();
  MessageFrames frames(channel, message, &spare_texts_);
  subscribers->ForEach([&frames](Client* const client) {
    client->AddPush(frames.For(client->Protocol()));
  });
  return subscribers->Size();
}

void PubSub::Confirm(Client* const client, const Heading& heading,
                     std::string_view channel, size_t channel_count) {
  // In one piece, since a client can name thousands of channels at once.
  std::string long_text;
  std::string& text =
      channel.size() < Frame::kMinSharedBytes ? spare_texts_[0] : long_text;
  text.assign(heading.For(client->Protocol()));
  reply::AppendBulkString(channel, &text);
  reply::AppendInt64(static_cast<int64_t>(channel_count), &text);
  client->AddReply(std::string_view(text));
}

void PubSub::Leave(Client* const client, ChannelDict::EntryRef channel) {
  Subscribers& subscribers = channel.Value();
  subscribers.Remove(client);
  if (subscribers.Empty()) {
    channels_->DeleteEntry(channel);
  }
}
}  // namespace erukv
