#include <cstdlib>
#include <iostream>

#include "server/memory_purger.h"
#include "server/server.h"
#include "server/server_options.h"

#ifdef REDIS_SIMPLE_USE_MIMALLOC
// Replaces the global operator new and delete, which every container and
// object allocation in the server goes through, with mimalloc. Include it
// in exactly one translation unit.
#include <mimalloc-new-delete.h>
#include <mimalloc.h>
#endif

namespace {
#ifdef REDIS_SIMPLE_USE_MIMALLOC
// Collects the calling thread's heap, returning its free pages to the
// system. mimalloc keeps freed pages for reuse for its purge delay, and
// returns them only when the thread allocates or frees near them again; the
// server calls this on each thread once a second while there is work
// (MemoryPurger).
void PurgeFreeMemory() { mi_collect(/*force=*/true); }
constexpr redis_simple::MemoryPurger::PurgeFunction kPurgeMemory =
    &PurgeFreeMemory;
#else
constexpr redis_simple::MemoryPurger::PurgeFunction kPurgeMemory = nullptr;
#endif
}  // namespace

int main(int argc, char* argv[]) {
#ifdef REDIS_SIMPLE_USE_MIMALLOC
  // mimalloc 3 keeps a freed page for 1 second, and arena memory 4, before
  // returning it to the system, where 2.x kept them 10 and 100 milliseconds.
  // MemoryPurger's collection, once a second, then found 3,000 idle clients'
  // buffers still held: their memory more than doubled on Linux. Keep 2.x's
  // delays, which still let a busy server reuse its pages.
  mi_option_set(mi_option_purge_delay, 10);
  mi_option_set(mi_option_arena_purge_mult, 10);
#endif
  const redis_simple::OptionsResult result =
      redis_simple::ParseServerOptions(argc, argv);
  if (result.status == redis_simple::OptionsStatus::kHelp) {
    std::cout << redis_simple::ServerUsage();
    return EXIT_SUCCESS;
  }
  if (result.status == redis_simple::OptionsStatus::kError) {
    std::cerr << "redis_simple: " << result.error << '\n'
              << redis_simple::ServerUsage();
    return EXIT_FAILURE;
  }
  const auto server = redis_simple::Server::Create(kPurgeMemory);
  return server->Run(result.options) ? EXIT_SUCCESS : EXIT_FAILURE;
}
