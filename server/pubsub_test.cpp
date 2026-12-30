#include "server/pubsub.h"

#include <gtest/gtest.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <map>
#include <memory>
#include <optional>
#include <random>
#include <set>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "containers/dict.h"
#include "containers/reply_buffer.h"
#include "server/client.h"
#include "server/db/db.h"
#include "server/output_buffer_limits.h"
#include "server/push_state.h"
#include "server/reply.h"
#include "server/server_context.h"
#include "server/subscribers.h"
#include "tcp/tcp.h"

namespace erukv {
class ClientOutputPeer {
 public:
  static void FillBlocks(Client* const client,
                         std::vector<iovec>* const blocks) {
    client->reply_buffer_.FillBlocks(blocks);
  }
};

class SubscribersPeer {
 public:
  // The slots of the set's tables, or 0 without a set.
  static size_t Slots(const Subscribers& subscribers) {
    size_t slots = 0;
    if (subscribers.HoldsSet()) {
      for (std::optional<size_t> cursor = 0; cursor.has_value(); ++slots) {
        cursor = subscribers.Set()->Scan(*cursor, [](Client*) {});
      }
    }
    return slots;
  }
};

namespace {
using namespace std::string_literals;  // NOLINT(google-build-using-namespace)

const ServerContext* TestServer() {
  // Leaked on purpose: static objects must be trivially destructible.
  static const ServerContext* const kServer =
      new ServerContext{.db = db::RedisDb::Create().release(),
                        .aof = nullptr,
                        .required_password = {},
                        .io_threads = {}};
  return kServer;
}

// A client and the other end of its socket.
class Peer {
 public:
  explicit Peer(
      reply::ProtocolVersion protocol = reply::ProtocolVersion::kResp2) {
    std::array<int, 2> fds{-1, -1};
    EXPECT_EQ(socketpair(AF_UNIX, SOCK_STREAM, 0, fds.data()), 0);
    EXPECT_EQ(tcp::NonBlock(fds[0]), tcp::TcpStatusCode::kOk);
    EXPECT_EQ(tcp::NonBlock(fds[1]), tcp::TcpStatusCode::kOk);
    auto connection = std::make_unique<connection::Connection>(
        connection::Context{.loop = nullptr, .fd = fds[0]});
    connection->SetState(connection::ConnectionState::kConnected);
    client_ = Client::Create(std::move(connection), TestServer());
    client_->SetProtocol(protocol);
    fd_ = fds[1];
  }
  Peer(const Peer&) = delete;
  Peer& operator=(const Peer&) = delete;
  Peer(Peer&&) = delete;
  Peer& operator=(Peer&&) = delete;
  ~Peer() { close(fd_); }

  [[nodiscard]] Client* Get() const { return client_.get(); }
  // Everything the client has to send, as it arrives.
  std::string Read() {
    std::string received;
    std::array<char, 16384> buffer{};
    while (true) {
      const bool pending = client_->HasPendingReplies();
      if (pending) {
        // A full socket makes this a would-block, not an error.
        client_->SendReply();
        EXPECT_EQ(client_->Connection()->State(),
                  connection::ConnectionState::kConnected);
      }
      const ssize_t size = read(fd_, buffer.data(), buffer.size());
      if (size > 0) {
        received.append(buffer.data(), static_cast<size_t>(size));
      } else if (!pending) {
        return received;
      }
    }
  }

 private:
  std::unique_ptr<Client> client_;
  int fd_{-1};
};

std::vector<Client*> Clients(const Subscribers& subscribers) {
  std::vector<Client*> clients;
  subscribers.ForEach(
      [&clients](Client* const client) { clients.push_back(client); });
  return clients;
}

// The start of a reply, which is a push in RESP3.
std::string Heading(reply::ProtocolVersion protocol, std::string_view kind) {
  std::string heading =
      protocol == reply::ProtocolVersion::kResp2 ? "*3\r\n" : ">3\r\n";
  reply::AppendBulkString(kind, &heading);
  return heading;
}

std::string Confirmation(reply::ProtocolVersion protocol, std::string_view kind,
                         std::string_view channel, size_t count) {
  std::string text = Heading(protocol, kind);
  reply::AppendBulkString(channel, &text);
  return text + ":" + std::to_string(count) + "\r\n";
}

std::string Message(reply::ProtocolVersion protocol, std::string_view channel,
                    std::string_view message) {
  std::string text = Heading(protocol, "message");
  reply::AppendBulkString(channel, &text);
  reply::AppendBulkString(message, &text);
  return text;
}
}  // namespace

TEST(SubscribersTest, HoldsOneClientItselfAndMoreInASet) {
  const Peer a;
  const Peer b;
  const Peer c;
  Subscribers subscribers;
  EXPECT_TRUE(subscribers.Empty());
  EXPECT_EQ(subscribers.Size(), 0);
  EXPECT_TRUE(Clients(subscribers).empty());

  subscribers.Add(a.Get());
  EXPECT_EQ(Clients(subscribers), std::vector<Client*>{a.Get()});
  subscribers.Add(b.Get());
  subscribers.Add(c.Get());
  EXPECT_EQ(subscribers.Size(), 3);
  std::vector<Client*> clients = Clients(subscribers);
  std::ranges::sort(clients);
  std::vector<Client*> expected{a.Get(), b.Get(), c.Get()};
  std::ranges::sort(expected);
  EXPECT_EQ(clients, expected);

  subscribers.Remove(a.Get());
  EXPECT_GT(SubscribersPeer::Slots(subscribers), 0);
  subscribers.Remove(c.Get());
  EXPECT_EQ(subscribers.Size(), 1);
  // Without a set again.
  EXPECT_EQ(SubscribersPeer::Slots(subscribers), 0);
  EXPECT_EQ(Clients(subscribers), std::vector<Client*>{b.Get()});
  subscribers.Remove(b.Get());
  EXPECT_TRUE(subscribers.Empty());
}

// What Redis 8.12.2 sent for these commands in RESP2, and in RESP3 but for
// the first byte of each reply and the null.
void ExpectTheBytesOfRedis(reply::ProtocolVersion protocol) {
  const bool resp2 = protocol == reply::ProtocolVersion::kResp2;
  const std::string type = resp2 ? "*" : ">";
  const std::string no_name = type + "3\r\n$11\r\nunsubscribe\r\n" +
                              (resp2 ? "$-1" : "_") + "\r\n:0\r\n";
  PubSub pubsub;
  Peer peer(protocol);
  Client* const client = peer.Get();

  pubsub.UnsubscribeAll(client);
  EXPECT_EQ(peer.Read(), no_name);
  pubsub.Unsubscribe(client, "missing");
  EXPECT_EQ(peer.Read(),
            type + "3\r\n$11\r\nunsubscribe\r\n$7\r\nmissing\r\n:0\r\n");

  pubsub.Subscribe(client, "news");
  pubsub.Subscribe(client, "");
  pubsub.Subscribe(client, "news");
  EXPECT_EQ(peer.Read(), type + "3\r\n$9\r\nsubscribe\r\n$4\r\nnews\r\n:1\r\n" +
                             type + "3\r\n$9\r\nsubscribe\r\n$0\r\n\r\n:2\r\n" +
                             type +
                             "3\r\n$9\r\nsubscribe\r\n$4\r\nnews\r\n:2\r\n");
  const std::string binary = "a\r\nb\0c"s;
  pubsub.Subscribe(client, binary);
  EXPECT_EQ(peer.Read(),
            type + "3\r\n$9\r\nsubscribe\r\n$6\r\n" + binary + "\r\n:3\r\n");

  EXPECT_EQ(pubsub.Publish("news", "hello"), 1);
  EXPECT_EQ(peer.Read(),
            type + "3\r\n$7\r\nmessage\r\n$4\r\nnews\r\n$5\r\nhello\r\n");
  EXPECT_EQ(pubsub.Publish("", ""), 1);
  EXPECT_EQ(peer.Read(), type + "3\r\n$7\r\nmessage\r\n$0\r\n\r\n$0\r\n\r\n");
  EXPECT_EQ(pubsub.Publish(binary, "\0\r\n\xff"s), 1);
  EXPECT_EQ(peer.Read(), type + "3\r\n$7\r\nmessage\r\n$6\r\n" + binary +
                             "\r\n$4\r\n\0\r\n\xff\r\n"s);
  // Around the size from which a frame is shared, and well past it.
  for (const size_t size : {950, 988, 989, 990, 1024, 3000, 100000}) {
    const std::string message(size, 'x');
    EXPECT_EQ(pubsub.Publish("news", message), 1);
    std::string expected = type + "3\r\n$7\r\nmessage\r\n$4\r\nnews\r\n$";
    expected.append(std::to_string(size)).append("\r\n");
    expected.append(message).append("\r\n");
    EXPECT_EQ(peer.Read(), expected);
  }
  EXPECT_EQ(pubsub.Publish("none", "m"), 0);
  EXPECT_EQ(peer.Read(), "");

  pubsub.Unsubscribe(client, "");
  pubsub.Unsubscribe(client, "other");
  pubsub.Unsubscribe(client, "news");
  EXPECT_EQ(peer.Read(),
            type + "3\r\n$11\r\nunsubscribe\r\n$0\r\n\r\n:2\r\n" + type +
                "3\r\n$11\r\nunsubscribe\r\n$5\r\nother\r\n:2\r\n" + type +
                "3\r\n$11\r\nunsubscribe\r\n$4\r\nnews\r\n:1\r\n");
  EXPECT_EQ(pubsub.Publish("news", "hello"), 0);
  pubsub.UnsubscribeAll(client);
  EXPECT_EQ(peer.Read(),
            type + "3\r\n$11\r\nunsubscribe\r\n$6\r\n" + binary + "\r\n:0\r\n");
  pubsub.UnsubscribeAll(client);
  EXPECT_EQ(peer.Read(), no_name);
  EXPECT_EQ(pubsub.ChannelCount(), 0);
}

TEST(PubSubTest, RepliesAndMessagesHaveTheBytesOfRedis) {
  ExpectTheBytesOfRedis(reply::ProtocolVersion::kResp2);
  ExpectTheBytesOfRedis(reply::ProtocolVersion::kResp3);
}

// Random operations of clients that come and go, against a map from each
// channel to its clients. Every client must get exactly the bytes the model
// expects, in order.
TEST(PubSubTest, RandomOperationsMatchAModel) {
  constexpr size_t kClients = 24;
  constexpr size_t kChannels = 40;
  constexpr int kOperations = 20000;
  std::mt19937 random(20261230);  // NOLINT(bugprone-random-generator-seed)
  const auto below = [&random](size_t bound) { return random() % bound; };
  const auto new_peer = [&below] {
    return std::make_unique<Peer>(below(2) == 0
                                      ? reply::ProtocolVersion::kResp2
                                      : reply::ProtocolVersion::kResp3);
  };

  std::vector<std::string> names;
  names.reserve(kChannels);
  for (size_t index = 0; index < kChannels; ++index) {
    names.push_back("channel-" + std::string(index % 20, 'n') +
                    std::to_string(index));
  }
  PubSub pubsub;
  std::vector<std::unique_ptr<Peer>> peers;
  peers.reserve(kClients);
  for (size_t index = 0; index < kClients; ++index) {
    peers.push_back(new_peer());
  }
  std::map<std::string, std::set<size_t>> model;
  std::vector<std::string> expected(kClients);
  const auto channels_of = [&model](size_t client) {
    return static_cast<size_t>(std::ranges::count_if(
        model,
        [client](const auto& entry) { return entry.second.contains(client); }));
  };
  const auto leave = [&model](size_t client, const std::string& name) {
    const auto entry = model.find(name);
    if (entry != model.end() && entry->second.erase(client) != 0 &&
        entry->second.empty()) {
      model.erase(entry);
    }
  };
  const auto leave_all = [&](size_t client) {
    for (const std::string& name : names) {
      leave(client, name);
    }
  };

  for (int operation = 0; operation < kOperations; ++operation) {
    const size_t index = below(kClients);
    Client* const client = peers[index]->Get();
    const reply::ProtocolVersion protocol = client->Protocol();
    // Few channels get most of the clients.
    const std::string& name = names[below(below(kChannels) + 1)];
    const size_t choice = below(100);
    if (choice < 40) {
      model[name].insert(index);
      pubsub.Subscribe(client, name);
      expected[index] +=
          Confirmation(protocol, "subscribe", name, channels_of(index));
    } else if (choice < 60) {
      leave(index, name);
      pubsub.Unsubscribe(client, name);
      expected[index] +=
          Confirmation(protocol, "unsubscribe", name, channels_of(index));
    } else if (choice < 62) {
      // The order of the names is free, so they are compared as a set.
      ASSERT_EQ(peers[index]->Read(), std::exchange(expected[index], {}));
      std::set<std::string> confirmed;
      const size_t count = channels_of(index);
      pubsub.UnsubscribeAll(client);
      std::string received = peers[index]->Read();
      for (size_t left = count; left > 0; --left) {
        const auto found = std::ranges::find_if(names, [&](const auto& other) {
          return received.starts_with(
              Confirmation(protocol, "unsubscribe", other, left - 1));
        });
        ASSERT_NE(found, names.end());
        EXPECT_TRUE(model[*found].contains(index));
        EXPECT_TRUE(confirmed.insert(*found).second);
        received.erase(
            0, Confirmation(protocol, "unsubscribe", *found, left - 1).size());
      }
      if (count > 0) {
        EXPECT_EQ(received, "");
      } else {
        EXPECT_EQ(received, Heading(protocol, "unsubscribe") +
                                std::string(reply::NullView(protocol)) +
                                ":0\r\n");
      }
      leave_all(index);
    } else if (choice < 65) {
      // Disconnects, and another client comes.
      ASSERT_EQ(peers[index]->Read(), std::exchange(expected[index], {}));
      pubsub.RemoveClient(client);
      EXPECT_EQ(peers[index]->Read(), "");
      leave_all(index);
      peers[index] = new_peer();
    } else {
      const std::string message(below(10) == 0 ? 1000 + below(100) : below(50),
                                static_cast<char>('a' + below(26)));
      const auto entry = model.find(name);
      const size_t count = entry == model.end() ? 0 : entry->second.size();
      ASSERT_EQ(pubsub.Publish(name, message), count);
      if (count > 0) {
        for (const size_t receiver : entry->second) {
          expected[receiver] +=
              Message(peers[receiver]->Get()->Protocol(), name, message);
        }
      }
    }
    std::erase_if(model,
                  [](const auto& entry) { return entry.second.empty(); });
    ASSERT_EQ(pubsub.ChannelCount(), model.size());
    if (below(4) == 0) {
      const size_t reader = below(kClients);
      ASSERT_EQ(peers[reader]->Read(), std::exchange(expected[reader], {}));
    }
  }
  for (size_t index = 0; index < kClients; ++index) {
    EXPECT_EQ(peers[index]->Read(), expected[index]);
    pubsub.RemoveClient(peers[index]->Get());
  }
  EXPECT_EQ(pubsub.ChannelCount(), 0);
}

// Enough of both that the tables grow, and shrink again while clients leave.
// A client takes two descriptors, and by default a process may open only 256
// on macOS and 512 on OpenBSD.
TEST(PubSubTest, ManyClientsAndChannelsLeaveNothingBehind) {
  constexpr size_t kClients = 100;
  constexpr size_t kChannels = 2000;
  PubSub pubsub;
  std::vector<std::unique_ptr<Peer>> peers;
  for (size_t index = 0; index < kClients; ++index) {
    peers.push_back(std::make_unique<Peer>());
    pubsub.Subscribe(peers.back()->Get(), "all");
  }
  Peer many;
  for (size_t index = 0; index < kChannels; ++index) {
    pubsub.Subscribe(many.Get(), "channel-" + std::to_string(index));
  }
  EXPECT_EQ(pubsub.ChannelCount(), kChannels + 1);
  for (size_t left = kClients; left > 0; --left) {
    ASSERT_EQ(pubsub.Publish("all", "m"), left);
    pubsub.RemoveClient(peers[left - 1]->Get());
    peers.pop_back();
  }
  EXPECT_EQ(pubsub.Publish("all", "m"), 0);
  for (size_t index = 0; index < kChannels; ++index) {
    ASSERT_EQ(pubsub.Publish("channel-" + std::to_string(index), "m"), 1);
  }
  pubsub.RemoveClient(many.Get());
  EXPECT_EQ(pubsub.ChannelCount(), 0);
  EXPECT_EQ(many.Get()->Push()->channels.Size(), 0);
  // Nothing to leave.
  pubsub.RemoveClient(many.Get());
}

// Else every message would walk the table that many more clients had.
TEST(PubSubTest, PublishShrinksATableAForkedChildHeldBack) {
  constexpr size_t kClients = 100;
  PubSub pubsub;
  std::vector<std::unique_ptr<Peer>> peers;
  for (size_t index = 0; index < kClients; ++index) {
    peers.push_back(std::make_unique<Peer>());
    pubsub.Subscribe(peers.back()->Get(), "channel");
    peers.back()->Read();
  }
  const auto slots = [&peers] {
    size_t count = 0;
    peers.front()->Get()->Push()->channels.ForEach(
        [&count](ChannelDict::EntryRef channel) {
          count = SubscribersPeer::Slots(channel.Value());
        });
    return count;
  };
  const size_t slots_of_all = slots();
  EXPECT_GE(slots_of_all, kClients);

  containers::SetDictResizePolicy(containers::DictResizePolicy::kAvoid);
  while (peers.size() > 2) {
    pubsub.RemoveClient(peers.back()->Get());
    peers.pop_back();
  }
  EXPECT_EQ(pubsub.Publish("channel", "during"), 2);
  EXPECT_EQ(slots(), slots_of_all);

  // Once the child is gone. A table shrinks to a quarter at most at a time.
  containers::SetDictResizePolicy(containers::DictResizePolicy::kEnabled);
  EXPECT_EQ(pubsub.Publish("channel", "after"), 2);
  EXPECT_EQ(slots(), slots_of_all / 4);
  EXPECT_EQ(pubsub.Publish("channel", "last"), 2);
  EXPECT_EQ(slots(), slots_of_all / 16);
  std::string expected;
  for (const std::string_view message : {"during", "after", "last"}) {
    expected += Message(reply::ProtocolVersion::kResp2, "channel", message);
  }
  for (const auto& peer : peers) {
    EXPECT_EQ(peer->Read(), expected);
    pubsub.RemoveClient(peer->Get());
  }
}

TEST(PubSubTest, HoldsALargeMessageOnceForAllSubscribers) {
  constexpr size_t kMessageBytes = size_t{1024} * 1024;
  PubSub pubsub;
  std::vector<std::unique_ptr<Peer>> peers;
  for (int index = 0; index < 20; ++index) {
    peers.push_back(std::make_unique<Peer>());
    pubsub.Subscribe(peers.back()->Get(), "channel");
    peers.back()->Read();
  }
  const std::string message(kMessageBytes, 'm');
  EXPECT_EQ(pubsub.Publish("channel", message), peers.size());

  // Every client would send the same bytes at the same address.
  const void* address = nullptr;
  for (const auto& peer : peers) {
    std::vector<iovec> blocks;
    ClientOutputPeer::FillBlocks(peer->Get(), &blocks);
    ASSERT_EQ(blocks.size(), 1);
    EXPECT_GT(blocks[0].iov_len, kMessageBytes);
    if (address == nullptr) {
      address = blocks[0].iov_base;
    }
    EXPECT_EQ(blocks[0].iov_base, address);
  }
  const std::string expected =
      Message(reply::ProtocolVersion::kResp2, "channel", message);
  for (const auto& peer : peers) {
    EXPECT_EQ(peer->Read(), expected);
    pubsub.RemoveClient(peer->Get());
  }
}

TEST(PubSubTest, MarksAClientOverItsLimitWhileOthersGetTheMessage) {
  constexpr size_t kLimit = 10000;
  // Copied into the output, and shared.
  for (const size_t size : {500, 1500}) {
    PubSub pubsub(OutputBufferLimits{.soft_bytes = 0, .hard_bytes = kLimit});
    const Peer slow;
    Peer reader(reply::ProtocolVersion::kResp3);
    pubsub.Subscribe(slow.Get(), "channel");
    pubsub.Subscribe(reader.Get(), "channel");
    reader.Read();
    const size_t confirmation = slow.Get()->PendingReplyBytes();

    const std::string message(size, 'm');
    const size_t frame =
        Message(reply::ProtocolVersion::kResp2, "channel", message).size();
    const size_t fits = (kLimit - confirmation) / frame;
    for (size_t sent = 1; sent <= fits + 3; ++sent) {
      // Counted also once it is over the limit, until it has closed.
      ASSERT_EQ(pubsub.Publish("channel", message), 2);
      EXPECT_EQ(reader.Read(),
                Message(reply::ProtocolVersion::kResp3, "channel", message));
      EXPECT_EQ(slow.Get()->ShouldCloseAfterReply(), sent > fits);
      EXPECT_EQ(slow.Get()->Push()->overflowed, sent > fits);
      EXPECT_EQ(slow.Get()->PendingReplyBytes(),
                confirmation + (std::min(sent, fits) * frame));
    }
    // One that would fit does not come after those it lost.
    EXPECT_EQ(pubsub.Publish("channel", ""), 2);
    EXPECT_EQ(slow.Get()->PendingReplyBytes(), confirmation + (fits * frame));
    EXPECT_FALSE(reader.Get()->ShouldCloseAfterReply());

    pubsub.RemoveClient(slow.Get());
    EXPECT_EQ(pubsub.Publish("channel", "m"), 1);
    pubsub.RemoveClient(reader.Get());
  }
}

TEST(PubSubTest, AConfirmationOverTheLimitClosesASubscriberToo) {
  PubSub pubsub(OutputBufferLimits{.soft_bytes = 0, .hard_bytes = 100});
  const Peer peer;
  pubsub.Subscribe(peer.Get(), "channel");
  EXPECT_FALSE(peer.Get()->ShouldCloseAfterReply());
  pubsub.Subscribe(peer.Get(), std::string(100, 'n'));
  EXPECT_TRUE(peer.Get()->ShouldCloseAfterReply());
  EXPECT_TRUE(peer.Get()->Push()->overflowed);
  pubsub.RemoveClient(peer.Get());
}

TEST(PubSubTest, CountsAClientAboutToCloseThatGetsNothing) {
  PubSub pubsub;
  Peer peer;
  pubsub.Subscribe(peer.Get(), "channel");
  peer.Read();
  peer.Get()->AddReply(reply::kOk);
  peer.Get()->CloseAfterReply();
  EXPECT_EQ(pubsub.Publish("channel", "small"), 1);
  EXPECT_EQ(pubsub.Publish("channel", std::string(5000, 'm')), 1);
  EXPECT_FALSE(peer.Get()->Push()->overflowed);
  // Nothing follows the reply that ends the connection.
  EXPECT_EQ(peer.Read(), "+OK\r\n");
  pubsub.RemoveClient(peer.Get());
}

TEST(PubSubTest, LimitsAndBufferSizesApplyWhileSubscribed) {
  constexpr size_t kLimit = size_t{32} * 1024 * 1024;
  PubSub pubsub;
  Peer peer;
  Client* const client = peer.Get();
  // With the query buffer.
  const size_t ordinary = client->BufferCapacity();
  const size_t subscribed = ordinary -
                            containers::ReplyBuffer::kDefaultBufferSize +
                            PushState::kBufferBytes;
  pubsub.Subscribe(client, "a");
  pubsub.Subscribe(client, "b");
  EXPECT_EQ(client->BufferCapacity(), subscribed);
  peer.Read();

  // Reads go on past the 8 MiB at which an ordinary client's pause.
  const std::string message(size_t{1024} * 1024, 'm');
  for (int index = 0; index < 31; ++index) {
    pubsub.Publish("a", message);
  }
  EXPECT_FALSE(client->ShouldPauseReads());
  EXPECT_FALSE(client->ShouldCloseAfterReply());
  pubsub.Unsubscribe(client, "a");
  pubsub.Publish("b", message);
  EXPECT_TRUE(client->ShouldCloseAfterReply());
  EXPECT_LE(client->PendingReplyBytes(), kLimit);
  peer.Read();
  pubsub.RemoveClient(client);

  // An ordinary client again, whichever way it leaves both channels.
  enum class Way : uint8_t { kOneByOne, kAll, kRemoved };
  for (const Way way : {Way::kOneByOne, Way::kAll, Way::kRemoved}) {
    SCOPED_TRACE(static_cast<int>(way));
    Peer other;
    pubsub.Subscribe(other.Get(), "a");
    pubsub.Subscribe(other.Get(), "b");
    other.Read();
    EXPECT_EQ(other.Get()->BufferCapacity(), subscribed);
    switch (way) {
      case Way::kOneByOne:
        pubsub.Unsubscribe(other.Get(), "a");
        other.Read();
        EXPECT_EQ(other.Get()->BufferCapacity(), subscribed);
        pubsub.Unsubscribe(other.Get(), "b");
        break;
      case Way::kAll:
        pubsub.UnsubscribeAll(other.Get());
        break;
      case Way::kRemoved:
        pubsub.RemoveClient(other.Get());
        break;
    }
    other.Read();
    // The idle sweep frees the small buffer, if leaving did not, and the query
    // buffer. The next reply gets a buffer of an ordinary client's size.
    other.Get()->ReleaseIdleBuffers();
    other.Get()->AddReply(reply::kOk);
    EXPECT_EQ(other.Get()->BufferCapacity(),
              containers::ReplyBuffer::kDefaultBufferSize);
    other.Read();
    EXPECT_GT(other.Get()->AddReply(std::string(kLimit + 1, 'r')), 0);
    EXPECT_TRUE(other.Get()->ShouldPauseReads());
    EXPECT_FALSE(other.Get()->ShouldCloseAfterReply());
    // Over its own limit it closes, but still gets what was queued.
    EXPECT_EQ(other.Get()->AddReply(std::string(kLimit, 'r')), 0);
    EXPECT_TRUE(other.Get()->ShouldCloseAfterReply());
    EXPECT_FALSE(other.Get()->Push()->overflowed);
  }
}
}  // namespace erukv
