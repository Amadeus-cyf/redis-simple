#include <cstdlib>
#include <iostream>

#include "server/memory_purger.h"
#include "server/server.h"
#include "server/server_options.h"

#ifdef ERUKV_USE_MIMALLOC
// Replaces the global operator new and delete, which every container and
// object allocation in the server goes through, with mimalloc. Include it
// in exactly one translation unit.
#include <mimalloc-new-delete.h>
#include <mimalloc.h>
#endif

namespace {
#ifdef ERUKV_USE_MIMALLOC
// Collects the calling thread's heap, returning its free pages to the
// system. mimalloc keeps freed pages for reuse for its purge delay, and
// returns them only when the thread allocates or frees near them again; the
// server calls this on each thread once a second while there is work
// (MemoryPurger).
void PurgeFreeMemory() { mi_collect(/*force=*/true); }
constexpr erukv::MemoryPurger::PurgeFunction kPurgeMemory = &PurgeFreeMemory;
#else
constexpr erukv::MemoryPurger::PurgeFunction kPurgeMemory = nullptr;
#endif
}  // namespace

int main(int argc, char* argv[]) {
  const erukv::OptionsResult result = erukv::ParseServerOptions(argc, argv);
  if (result.status == erukv::OptionsStatus::kHelp) {
    std::cout << erukv::ServerUsage();
    return EXIT_SUCCESS;
  }
  if (result.status == erukv::OptionsStatus::kError) {
    std::cerr << "erukv: " << result.error << '\n' << erukv::ServerUsage();
    return EXIT_FAILURE;
  }
  const auto server = erukv::Server::Create(kPurgeMemory);
  return server->Run(result.options) ? EXIT_SUCCESS : EXIT_FAILURE;
}
