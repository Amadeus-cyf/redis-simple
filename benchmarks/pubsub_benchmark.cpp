#include <benchmark/benchmark.h>
#include <fcntl.h>
#include <unistd.h>

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "connection/connection.h"
#include "server/client.h"
#include "server/db/db.h"
#include "server/pubsub.h"
#include "server/server_context.h"

// The registry of channels, without a server or sockets: clients write to
// /dev/null, which takes everything at once. Compare instructions, as
// benchmarks/README.md describes.
namespace erukv {
namespace {
std::unique_ptr<Client> MakeClient(const ServerContext* const server) {
  const int fd = open("/dev/null", O_WRONLY | O_CLOEXEC);
  if (fd < 0) {
    std::perror("open /dev/null");
    std::abort();
  }
  auto connection = std::make_unique<connection::Connection>(
      connection::Context{.loop = nullptr, .fd = fd});
  connection->SetState(connection::ConnectionState::kConnected);
  return Client::Create(std::move(connection), server);
}

// Sends all a client has to get, as the server does before it polls.
void Send(Client* const client) {
  while (client->HasPendingReplies()) {
    if (client->SendReply() <= 0) {
      std::abort();
    }
  }
}

// Functions of their own, so that a profile tells each from the setup.
[[gnu::noinline]] size_t PublishAndSend(
    PubSub* const pubsub, const std::vector<std::unique_ptr<Client>>& clients,
    const std::string& message) {
  const size_t receivers = pubsub->Publish("channel", message);
  for (const std::unique_ptr<Client>& client : clients) {
    Send(client.get());
  }
  return receivers;
}

[[gnu::noinline]] void SubscribeToAll(PubSub* const pubsub,
                                      Client* const client,
                                      const std::vector<std::string>& names) {
  // As many confirmations as a client that pipelines gets in one write.
  constexpr size_t kNamesPerWrite = 100;
  for (size_t index = 0; index < names.size(); ++index) {
    pubsub->Subscribe(client, names[index]);
    if ((index + 1) % kNamesPerWrite == 0) {
      Send(client);
    }
  }
  Send(client);
}

[[gnu::noinline]] void Disconnect(PubSub* const pubsub, Client* const client) {
  pubsub->RemoveClient(client);
}

// This process' resident memory, or 0 where there is no /proc/self/statm.
size_t ResidentBytes() {
  std::ifstream statm("/proc/self/statm");
  size_t total_pages = 0;
  size_t resident_pages = 0;
  statm >> total_pages >> resident_pages;
  return resident_pages * static_cast<size_t>(sysconf(_SC_PAGESIZE));
}

std::vector<std::string> ChannelNames(size_t count) {
  std::vector<std::string> names;
  names.reserve(count);
  for (size_t index = 0; index < count; ++index) {
    std::string digits = std::to_string(index);
    names.push_back("channel:" + std::string(8 - digits.size(), '0') + digits);
  }
  return names;
}

// One message to every client of a channel, and its way out.
void PubSubPublish(benchmark::State& state) {
  const auto db = db::RedisDb::Create();
  const ServerContext server{.db = db.get(),
                             .aof = nullptr,
                             .required_password = {},
                             .io_threads = {}};
  PubSub pubsub;
  std::vector<std::unique_ptr<Client>> clients;
  for (int64_t index = 0; index < state.range(0); ++index) {
    clients.push_back(MakeClient(&server));
    pubsub.Subscribe(clients.back().get(), "channel");
    Send(clients.back().get());
  }
  const std::string message(static_cast<size_t>(state.range(1)), 'm');
  for (auto _ : state) {
    (void)_;
    benchmark::DoNotOptimize(PublishAndSend(&pubsub, clients, message));
  }
  state.SetItemsProcessed(state.iterations() * state.range(0));
  for (const std::unique_ptr<Client>& client : clients) {
    pubsub.RemoveClient(client.get());
  }
}

// One client that subscribes to names of 16 bytes nobody has, and is then
// closed.
void PubSubSubscribeAndDisconnect(benchmark::State& state) {
  const auto db = db::RedisDb::Create();
  const ServerContext server{.db = db.get(),
                             .aof = nullptr,
                             .required_password = {},
                             .io_threads = {}};
  const std::vector<std::string> names =
      ChannelNames(static_cast<size_t>(state.range(0)));
  PubSub pubsub;
  // Of the first iteration, as later ones use the memory it freed.
  size_t resident_bytes = 0;
  for (auto _ : state) {
    (void)_;
    const std::unique_ptr<Client> client = MakeClient(&server);
    const size_t before = resident_bytes == 0 ? ResidentBytes() : 0;
    SubscribeToAll(&pubsub, client.get(), names);
    if (resident_bytes == 0) {
      resident_bytes = ResidentBytes() - before;
    }
    Disconnect(&pubsub, client.get());
  }
  state.counters["bytes_per_name"] =
      static_cast<double>(resident_bytes) / static_cast<double>(names.size());
  state.SetItemsProcessed(state.iterations() * state.range(0));
}
}  // namespace

// NOLINTBEGIN(cppcoreguidelines-avoid-non-const-global-variables,bugprone-throwing-static-initialization)
BENCHMARK(PubSubPublish)
    ->ArgNames({"clients", "bytes"})
    ->Args({1, 100})
    ->Args({1000, 100})
    ->Args({1000, 3000});
BENCHMARK(PubSubSubscribeAndDisconnect)
    ->ArgName("names")
    ->Arg(1000)
    ->Arg(100000)
    // Just after the client's set has grown, so with both of its tables.
    ->Arg(196700)
    ->Arg(200000)
    ->Arg(1000000);
// NOLINTEND(cppcoreguidelines-avoid-non-const-global-variables,bugprone-throwing-static-initialization)
}  // namespace erukv
