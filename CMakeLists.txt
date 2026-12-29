cmake_minimum_required(VERSION 3.21)
project(redis_simple LANGUAGES C CXX)

option(REDIS_SIMPLE_WARNINGS_AS_ERRORS "Treat project warnings as errors" OFF)
option(REDIS_SIMPLE_BUILD_FUZZERS "Build Clang libFuzzer targets" OFF)
option(REDIS_SIMPLE_USE_MIMALLOC
  "Allocate the server's C++ objects with the bundled mimalloc" ON)
option(REDIS_SIMPLE_BENCHMARK_WITH_MIMALLOC
  "Build redis_simple_benchmarks with mimalloc, to compare allocators" OFF)
option(REDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT
  "Measurement builds only: take the hash seed from REDIS_SIMPLE_HASH_SEED"
  OFF)

set(CMAKE_CXX_STANDARD 23)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_CXX_VISIBILITY_PRESET hidden)
set(CMAKE_VISIBILITY_INLINES_HIDDEN ON)

# CMake archives LTO objects with llvm-ar, and finds none on OpenBSD, which
# installs LLVM's archiver as ar and ranlib. project() has already written
# the missing path into these rules, so they are replaced.
if(CMAKE_SYSTEM_NAME STREQUAL "OpenBSD" AND
   CMAKE_CXX_COMPILER_ID STREQUAL "Clang")
  foreach(lang IN ITEMS C CXX)
    set(CMAKE_${lang}_ARCHIVE_CREATE_IPO
      "<CMAKE_AR> cr <TARGET> <LINK_FLAGS> <OBJECTS>")
    set(CMAKE_${lang}_ARCHIVE_APPEND_IPO
      "<CMAKE_AR> r <TARGET> <LINK_FLAGS> <OBJECTS>")
    set(CMAKE_${lang}_ARCHIVE_FINISH_IPO "<CMAKE_RANLIB> <TARGET>")
  endforeach()
endif()

find_package(spdlog QUIET)
find_package(Threads REQUIRED)

add_custom_target(
  format
  COMMAND "${CMAKE_SOURCE_DIR}/scripts/format.sh"
  WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}"
  COMMENT "Format project C++ sources with clang-format"
  VERBATIM
)

add_custom_target(
  check-format
  COMMAND "${CMAKE_SOURCE_DIR}/scripts/format.sh" --check
  WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}"
  COMMENT "Check project C++ source formatting"
  VERBATIM
)

function(redis_simple_collect_sources out_var)
  set(sources)
  foreach(source_dir IN LISTS ARGN)
    file(GLOB_RECURSE dir_sources CONFIGURE_DEPENDS
      "${CMAKE_SOURCE_DIR}/${source_dir}/*.cpp"
      "${CMAKE_SOURCE_DIR}/${source_dir}/*.h"
    )
    list(APPEND sources ${dir_sources})
  endforeach()
  set(${out_var} ${sources} PARENT_SCOPE)
endfunction()

function(redis_simple_exclude_sources source_var)
  foreach(pattern IN LISTS ARGN)
    list(FILTER ${source_var} EXCLUDE REGEX "${pattern}")
  endforeach()
  set(${source_var} ${${source_var}} PARENT_SCOPE)
endfunction()

function(redis_simple_configure_target target)
  target_compile_features(${target} PRIVATE cxx_std_23)
  target_include_directories(${target} PRIVATE ${CMAKE_SOURCE_DIR})
  if(MSVC)
    target_compile_options(${target} PRIVATE /W4)
    if(REDIS_SIMPLE_WARNINGS_AS_ERRORS)
      target_compile_options(${target} PRIVATE /WX)
    endif()
  else()
    target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
    if(REDIS_SIMPLE_WARNINGS_AS_ERRORS)
      target_compile_options(${target} PRIVATE -Werror)
    endif()
  endif()
  if(TARGET spdlog::spdlog)
    target_compile_definitions(${target} PRIVATE REDIS_SIMPLE_USE_SPDLOG)
    target_link_libraries(${target} PRIVATE spdlog::spdlog)
  endif()
endfunction()

function(redis_simple_add_executable target)
  add_executable(${target} ${ARGN})
  redis_simple_configure_target(${target})
endfunction()

function(redis_simple_add_gtest_suite suite_name)
  add_test(
    NAME redis_simple_unit_${suite_name}
    COMMAND redis_simple_tests --gtest_filter=${suite_name}.*
  )
  set_tests_properties(redis_simple_unit_${suite_name} PROPERTIES LABELS unit)
endfunction()

redis_simple_collect_sources(REDIS_SIMPLE_CORE_SOURCES
  connection
  event_loop
  containers
  server
  data_types
  tcp
  utils
)
redis_simple_exclude_sources(REDIS_SIMPLE_CORE_SOURCES
  "_test\\.cpp$"
  "/server/main\\.cpp$"
)
# kqueue on macOS and the BSDs, epoll on Linux, as Redis' ae.c chooses.
if(CMAKE_SYSTEM_NAME MATCHES "^(Darwin|FreeBSD|OpenBSD|NetBSD|DragonFly)$")
  redis_simple_exclude_sources(REDIS_SIMPLE_CORE_SOURCES
    "/event_loop/epoll_poller\\.(cpp|h)$"
  )
elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
  redis_simple_exclude_sources(REDIS_SIMPLE_CORE_SOURCES
    "/event_loop/kqueue_poller\\.(cpp|h)$"
  )
else()
  message(FATAL_ERROR "Unsupported platform: ${CMAKE_SYSTEM_NAME}")
endif()

redis_simple_collect_sources(REDIS_SIMPLE_CLI_SOURCES cli)
redis_simple_exclude_sources(REDIS_SIMPLE_CLI_SOURCES "_test\\.cpp$")

add_library(redis_simple_core STATIC ${REDIS_SIMPLE_CORE_SOURCES})
redis_simple_configure_target(redis_simple_core)
if(REDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT)
  target_compile_definitions(redis_simple_core
    PRIVATE REDIS_SIMPLE_HASH_SEED_FROM_ENVIRONMENT)
endif()
target_link_libraries(redis_simple_core PUBLIC Threads::Threads)

add_library(redis_simple_cli STATIC ${REDIS_SIMPLE_CLI_SOURCES})
redis_simple_configure_target(redis_simple_cli)
target_link_libraries(redis_simple_cli PRIVATE redis_simple_core)

redis_simple_add_executable(redis_simple "server/main.cpp")
target_link_libraries(redis_simple PRIVATE redis_simple_core)

# Sanitizers replace the allocator themselves, so their builds keep the
# default one.
string(FIND "${CMAKE_CXX_FLAGS}" "-fsanitize" REDIS_SIMPLE_SANITIZED)
set(REDIS_SIMPLE_MIMALLOC_ALLOWED OFF)
if(REDIS_SIMPLE_SANITIZED EQUAL -1)
  set(REDIS_SIMPLE_MIMALLOC_ALLOWED ON)
endif()
if(REDIS_SIMPLE_MIMALLOC_ALLOWED AND
   (REDIS_SIMPLE_USE_MIMALLOC OR REDIS_SIMPLE_BENCHMARK_WITH_MIMALLOC))
  # Static library only. Executables replace global operator new and delete
  # instead of overriding libc malloc, which works the same way on Linux and
  # macOS.
  set(MI_OVERRIDE OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_SHARED OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_OBJECT OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_TESTS OFF CACHE BOOL "" FORCE)
  # mimalloc 3 keeps each page's 128-byte header in an array at the start of
  # the page's 256 MiB area, and never returns the array to the OS. Two
  # defaults of that layout cost memory here and were set back (measured on
  # Linux arm64 with mimalloc 3.7.1). 3.7.3 made both values its own
  # defaults, except the first on Apple arm64, where it is still 5. Both stay
  # set, so a release that changes a default again cannot bring its cost back:
  # - MI_PAGE_META_IDX_MUL=5 spreads neighbouring pages' headers over the
  #   array, so 3,000 clients' first read buffers touched all 512 KiB of it:
  #   idle, the clients held 3,304 KiB where mimalloc 2 held 2,960. 1 keeps
  #   the headers in page order: 2,992 KiB.
  # - MI_PAGE_META_SMALL_IS_ALIGNED=1 also puts the header of a page of small
  #   blocks (up to 10 KiB) in front of its blocks, where a sized delete of
  #   up to 1 KiB finds it without the array. A 64 KiB page of 4 KiB blocks
  #   then holds 15, not 16: a key with a 4,095-byte value took 4,477 bytes
  #   where mimalloc 2 took 4,198. 0 takes 4,202.
  # mimalloc does not document the first name, and its MI_OPT_FREE_SMALL
  # option sets the second, so a version that renames one must fail here
  # instead of dropping the setting unnoticed.
  #
  # 3.7.3 brought most of the second one's cost back another way: it starts
  # the first block of a page of 4 or 8 KiB blocks at an offset too, so that
  # their headers do not share one cache set (microsoft/mimalloc#1543), and
  # most of those pages lose a block to it. Only MI_PAGE_LARGE_CACHE_OFFSET=0
  # turns that off, with every other page's offset; CLAUDE.md has what each
  # choice costs.
  set(REDIS_SIMPLE_MIMALLOC_LAYOUT
      "MI_PAGE_META_IDX_MUL=1;MI_PAGE_META_SMALL_IS_ALIGNED=0")
  file(READ "third_party/mimalloc/include/mimalloc/config.h"
       REDIS_SIMPLE_MIMALLOC_CONFIG)
  foreach(definition IN LISTS REDIS_SIMPLE_MIMALLOC_LAYOUT)
    string(REGEX REPLACE "=.*" "" name "${definition}")
    string(FIND "${REDIS_SIMPLE_MIMALLOC_CONFIG}" "#if !defined(${name})"
           REDIS_SIMPLE_MIMALLOC_READS_NAME)
    if(REDIS_SIMPLE_MIMALLOC_READS_NAME EQUAL -1)
      message(FATAL_ERROR
              "third_party/mimalloc no longer reads ${name}: find what "
              "replaced it, and measure idle clients and 4 KiB values again")
    endif()
  endforeach()
  # An allocation that finds no free block in the first page of its size
  # class searches the class's queue of pages. mimalloc 3 leaves two full
  # pages of each class up to 10 KiB in that queue (up to ten while other
  # threads' frees keep reviving them), where later searches visit them
  # again, and abandons the other full pages for any thread to take over.
  # MI_DEFAULT_PAGE_FULL_RETAIN=0 leaves none there (up to eight while
  # frees revive them): a search abandons each full page it finds, so the
  # next search skips it. mimalloc 3 also adds one block at a time to a page
  # of 5 KiB blocks, where mimalloc 2 added four, so nearly every 4 KiB
  # value searches. Against 3.7.2's default, 0 took 0.50% off
  # large-values' instructions on Linux arm64, as -1 did there; -1 took
  # 0.62% off on x86_64. The one-block steps, most of the rest of that
  # workload's gap to mimalloc 2, are constants in src/alloc/page.c that no
  # definition reaches.
  # Never set -1, which also turns abandonment off (src/heap/theap.c): full
  # pages then wait in their thread's full queue, which mimalloc scans 8
  # pages at a time, until a scan finds the blocks other threads freed in
  # them. With --io-threads 4, whose threads free the replies the main
  # thread allocates, a GET load of a 12,000-byte value took a server
  # holding 2M keys from 397 to 772 MiB, where 0 and the default stayed at
  # 397 MiB: an abandoned page that other threads' frees empty is freed at
  # once. MIMALLOC_PAGE_FULL_RETAIN in the environment still overrides the
  # default. mimalloc does not document the definition either, so a version
  # that stops reading it fails here too.
  set(REDIS_SIMPLE_MIMALLOC_DEFAULTS "MI_DEFAULT_PAGE_FULL_RETAIN=0")
  file(READ "third_party/mimalloc/src/util/options.c"
       REDIS_SIMPLE_MIMALLOC_OPTIONS)
  foreach(definition IN LISTS REDIS_SIMPLE_MIMALLOC_DEFAULTS)
    string(REGEX REPLACE "=.*" "" name "${definition}")
    string(FIND "${REDIS_SIMPLE_MIMALLOC_OPTIONS}" "#ifndef ${name}"
           REDIS_SIMPLE_MIMALLOC_READS_NAME)
    if(REDIS_SIMPLE_MIMALLOC_READS_NAME EQUAL -1)
      message(FATAL_ERROR
              "third_party/mimalloc no longer reads ${name}: find what "
              "replaced it, and measure the large-values workload again")
    endif()
  endforeach()
  set(MI_EXTRA_CPPDEFS
      "${REDIS_SIMPLE_MIMALLOC_LAYOUT};${REDIS_SIMPLE_MIMALLOC_DEFAULTS}"
      CACHE STRING "" FORCE)
  # mimalloc 3 defaults to FULL on Linux, which purges nothing smaller than a
  # 2 MiB transparent huge page: 3,000 idle clients' freed buffers stayed
  # resident, 2.7 MiB grew to 6.7 MiB. ON still lets the kernel back large
  # regions with huge pages, but purges by page, as mimalloc 2 did.
  set(MI_ALLOW_THP ON CACHE STRING "" FORCE)
  # mimalloc 3 counts statistics and samples for its profiler on every
  # allocation that leaves the fast path, and a release build has both on
  # by default. Neither is read here. Against 3.7.2 with both on, turning
  # them off saved 0.43% of large-values' instructions on Linux arm64, and
  # as much on Linux x86_64, where that is at its noise band.
  set(MI_STATS OFF CACHE STRING "" FORCE)
  set(MI_PROFILE OFF CACHE STRING "" FORCE)
  add_subdirectory("third_party/mimalloc" EXCLUDE_FROM_ALL)
endif()
# Keeps an executable's replacement operator new and delete exported. The C++
# library frees some of what inline code in the executable allocates, such as
# a std::thread's state, with the operator delete the executable exports. With
# LTO, Apple's linker may inline a global function into every caller and drop
# it, as it did each operator delete with mimalloc 3: the library then freed
# mimalloc's memory with the system's free, and the server aborted at exit.
function(redis_simple_export_new_and_delete target)
  if(APPLE)
    target_link_options(${target} PRIVATE
      "LINKER:-exported_symbol,__Znw*" "LINKER:-exported_symbol,__Zna*"
      "LINKER:-exported_symbol,__Zdl*" "LINKER:-exported_symbol,__Zda*")
  endif()
endfunction()

if(REDIS_SIMPLE_MIMALLOC_ALLOWED AND REDIS_SIMPLE_USE_MIMALLOC)
  target_link_libraries(redis_simple PRIVATE mimalloc-static)
  redis_simple_export_new_and_delete(redis_simple)
  target_compile_definitions(redis_simple PRIVATE REDIS_SIMPLE_USE_MIMALLOC)
endif()

add_subdirectory("third_party/googletest")
enable_testing()

redis_simple_collect_sources(REDIS_SIMPLE_UNIT_TEST_SOURCES
  cli
  connection
  event_loop
  containers
  server
  data_types
  tcp
  utils
)
list(FILTER REDIS_SIMPLE_UNIT_TEST_SOURCES INCLUDE REGEX "_test\\.cpp$")

redis_simple_add_executable(redis_simple_tests ${REDIS_SIMPLE_UNIT_TEST_SOURCES})
target_link_libraries(
  redis_simple_tests
  PRIVATE
    redis_simple_cli
    redis_simple_core
    GTest::gtest_main
)

redis_simple_add_gtest_suite(StringsTest)
redis_simple_add_gtest_suite(PosixTest)
redis_simple_add_gtest_suite(Crc64Test)
redis_simple_add_gtest_suite(LzfTest)
redis_simple_add_gtest_suite(RdbTest)
redis_simple_add_gtest_suite(RdbBackgroundSaveTest)
redis_simple_add_gtest_suite(DictStringTest)
redis_simple_add_gtest_suite(DictIntTest)
redis_simple_add_gtest_suite(DictResizePolicyTest)
redis_simple_add_gtest_suite(DictRehashSomeTest)
redis_simple_add_gtest_suite(DictRehashStepTest)
redis_simple_add_gtest_suite(HandleSetTest)
redis_simple_add_gtest_suite(CompactStringTest)
redis_simple_add_gtest_suite(DynamicBufferTest)
redis_simple_add_gtest_suite(DynamicBufferDeathTest)
redis_simple_add_gtest_suite(ReplyBufferDeathTest)
redis_simple_add_gtest_suite(LoopTest)
redis_simple_add_gtest_suite(IntsetTest)
redis_simple_add_gtest_suite(IntsetDeathTest)
redis_simple_add_gtest_suite(ListpackTest)
redis_simple_add_gtest_suite(ListpackReaderTest)
redis_simple_add_gtest_suite(WidenCompactBacklensTest)
redis_simple_add_gtest_suite(ListpackDeathTest)
redis_simple_add_gtest_suite(QuicklistTest)
redis_simple_add_gtest_suite(ReplyBufferTest)
redis_simple_add_gtest_suite(SkiplistTest)
redis_simple_add_gtest_suite(SkiplistDeathTest)
redis_simple_add_gtest_suite(CustomSkiplistTest)
redis_simple_add_gtest_suite(CommandTableTest)
redis_simple_add_gtest_suite(RedisDbTest)
redis_simple_add_gtest_suite(RedisObjectTest)
redis_simple_add_gtest_suite(RedisObjectDeathTest)
redis_simple_add_gtest_suite(ActiveExpireTest)
redis_simple_add_gtest_suite(AofTest)
redis_simple_add_gtest_suite(BackgroundJobsTest)
redis_simple_add_gtest_suite(BackgroundJobsForkTest)
redis_simple_add_gtest_suite(ManifestTest)
redis_simple_add_gtest_suite(IncrementalSyncTest)
redis_simple_add_gtest_suite(SnapshotSyncTest)
redis_simple_add_gtest_suite(ServerOptionsTest)
redis_simple_add_gtest_suite(ServerTest)
redis_simple_add_gtest_suite(IoThreadTest)
redis_simple_add_gtest_suite(IoThreadDeathTest)
redis_simple_add_gtest_suite(IdleClientSweeperTest)
redis_simple_add_gtest_suite(MemoryPurgerTest)
redis_simple_add_gtest_suite(ShutdownTest)
redis_simple_add_gtest_suite(MultiStateTest)
redis_simple_add_gtest_suite(ReplyTest)
redis_simple_add_gtest_suite(ReplyDeathTest)
redis_simple_add_gtest_suite(FloatsTest)
redis_simple_add_gtest_suite(IntegersTest)
redis_simple_add_gtest_suite(SipHashTest)
redis_simple_add_gtest_suite(SizeClassTest)
redis_simple_add_gtest_suite(SplitArgsTest)
redis_simple_add_gtest_suite(ListTest)
redis_simple_add_gtest_suite(ListEncodingTest)
redis_simple_add_gtest_suite(SetTest)
redis_simple_add_gtest_suite(SetAlgebraTest)
redis_simple_add_gtest_suite(SetDeathTest)
redis_simple_add_gtest_suite(HashTest)
redis_simple_add_gtest_suite(HashEncodingTest)
redis_simple_add_gtest_suite(ZSetListpackTest)
redis_simple_add_gtest_suite(ZSetSkiplistTest)
redis_simple_add_gtest_suite(ZSetSkiplistStandaloneTest)
redis_simple_add_gtest_suite(ZSetTest)
redis_simple_add_gtest_suite(ZSetEncodingTest)
redis_simple_add_gtest_suite(RespParserTest)
redis_simple_add_gtest_suite(ConnectionTest)
redis_simple_add_gtest_suite(ClientTest)
redis_simple_add_gtest_suite(ProtectedModeTest)
redis_simple_add_gtest_suite(RequestParserTest)
redis_simple_add_gtest_suite(TcpTest)

redis_simple_add_executable(redis_simple_integration_tcp_server "integration/tcp/server_test.cpp")
target_link_libraries(redis_simple_integration_tcp_server PRIVATE redis_simple_core)

redis_simple_add_executable(redis_simple_integration_tcp_client "integration/tcp/client_test.cpp")
target_link_libraries(redis_simple_integration_tcp_client PRIVATE redis_simple_core)

redis_simple_add_executable(
  redis_simple_integration_key_client
  "integration/commands/key_client_test.cpp"
)
target_link_libraries(redis_simple_integration_key_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_connection_client
  "integration/commands/connection_client_test.cpp"
)
target_link_libraries(redis_simple_integration_connection_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_string_client
  "integration/commands/string_client_test.cpp"
)
target_link_libraries(redis_simple_integration_string_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_set_client
  "integration/commands/set_client_test.cpp"
)
target_link_libraries(redis_simple_integration_set_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_list_client
  "integration/commands/list_client_test.cpp"
)
target_link_libraries(redis_simple_integration_list_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_zset_client
  "integration/commands/zset_client_test.cpp"
)
target_link_libraries(redis_simple_integration_zset_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_hash_client
  "integration/commands/hash_client_test.cpp"
)
target_link_libraries(redis_simple_integration_hash_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_transaction_client
  "integration/commands/transaction_client_test.cpp"
)
target_link_libraries(redis_simple_integration_transaction_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_aof_client
  "integration/aof_client_test.cpp"
)
target_link_libraries(redis_simple_integration_aof_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_rdb_client
  "integration/rdb_client_test.cpp"
)
target_link_libraries(redis_simple_integration_rdb_client PRIVATE redis_simple_cli)

redis_simple_add_executable(
  redis_simple_integration_io_threads_client
  "integration/io_threads_client_test.cpp"
)
target_link_libraries(redis_simple_integration_io_threads_client PRIVATE redis_simple_cli)

add_test(
  NAME redis_simple_integration_tcp
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_tcp.sh"
    $<TARGET_FILE:redis_simple_integration_tcp_server>
    $<TARGET_FILE:redis_simple_integration_tcp_client>
)

add_test(
  NAME redis_simple_integration_server_lifecycle
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_server_lifecycle_test.sh"
    $<TARGET_FILE:redis_simple>
)

foreach(variant IN ITEMS "" _io_threads _command_base)
  add_test(
    NAME redis_simple_integration_aof${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_aof_integration_test.sh"
      $<TARGET_FILE:redis_simple>
      $<TARGET_FILE:redis_simple_integration_aof_client>
  )
endforeach()
foreach(variant IN ITEMS "" _io_threads)
  add_test(
    NAME redis_simple_integration_rdb${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_rdb_integration_test.sh"
      $<TARGET_FILE:redis_simple>
      $<TARGET_FILE:redis_simple_integration_rdb_client>
  )
endforeach()
set_tests_properties(
  redis_simple_integration_rdb_io_threads
  PROPERTIES ENVIRONMENT "REDIS_SIMPLE_SERVER_ARGS=--io-threads 4"
)
# Rewrites fork while the I/O threads run, which the fork hooks pause.
set_tests_properties(
  redis_simple_integration_aof_io_threads
  PROPERTIES ENVIRONMENT "REDIS_SIMPLE_SERVER_ARGS=--io-threads 4"
)
# The base file as commands instead of Redis' default RDB preamble.
set_tests_properties(
  redis_simple_integration_aof_command_base
  PROPERTIES ENVIRONMENT "REDIS_SIMPLE_SERVER_ARGS=--aof-use-rdb-preamble no"
)

add_test(
  NAME redis_simple_integration_command_key
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_key_client>
)

add_test(
  NAME redis_simple_integration_command_connection
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_connection_client>
)

add_test(
  NAME redis_simple_integration_command_string
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_string_client>
)

add_test(
  NAME redis_simple_integration_command_set
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_set_client>
)

add_test(
  NAME redis_simple_integration_command_list
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_list_client>
)

add_test(
  NAME redis_simple_integration_command_zset
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_zset_client>
)

add_test(
  NAME redis_simple_integration_command_hash
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_hash_client>
)

add_test(
  NAME redis_simple_integration_command_transaction
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:redis_simple>
    $<TARGET_FILE:redis_simple_integration_transaction_client>
)

# Many concurrent pipelined clients, against a server without I/O threads and
# one whose batches are large enough to share across them.
foreach(variant IN ITEMS plain io_threads)
  add_test(
    NAME redis_simple_integration_concurrent_clients_${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
      $<TARGET_FILE:redis_simple>
      $<TARGET_FILE:redis_simple_integration_io_threads_client>
  )
  set_tests_properties(
    redis_simple_integration_concurrent_clients_${variant}
    PROPERTIES
      LABELS integration
      RESOURCE_LOCK redis_simple_port_8080
  )
endforeach()
set_tests_properties(
  redis_simple_integration_concurrent_clients_io_threads
  PROPERTIES ENVIRONMENT "REDIS_SIMPLE_SERVER_ARGS=--io-threads 4"
)

# The command families again against a server with I/O threads, which defers
# every read and write to batches handled before the event loop waits.
foreach(family IN ITEMS key connection string set list zset hash transaction)
  add_test(
    NAME redis_simple_integration_command_${family}_io_threads
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
      $<TARGET_FILE:redis_simple>
      $<TARGET_FILE:redis_simple_integration_${family}_client>
  )
  set_tests_properties(
    redis_simple_integration_command_${family}_io_threads
    PROPERTIES
      ENVIRONMENT "REDIS_SIMPLE_SERVER_ARGS=--io-threads 4"
      LABELS integration
      RESOURCE_LOCK redis_simple_port_8080
  )
endforeach()

set_tests_properties(
  redis_simple_integration_tcp
  redis_simple_integration_server_lifecycle
  redis_simple_integration_aof
  redis_simple_integration_aof_io_threads
  redis_simple_integration_aof_command_base
  redis_simple_integration_rdb
  redis_simple_integration_rdb_io_threads
  redis_simple_integration_command_connection
  redis_simple_integration_command_key
  redis_simple_integration_command_string
  redis_simple_integration_command_set
  redis_simple_integration_command_list
  redis_simple_integration_command_zset
  redis_simple_integration_command_hash
  redis_simple_integration_command_transaction
  PROPERTIES
    LABELS integration
)
set_tests_properties(
  redis_simple_integration_tcp
  redis_simple_integration_command_connection
  redis_simple_integration_command_key
  redis_simple_integration_command_string
  redis_simple_integration_command_set
  redis_simple_integration_command_list
  redis_simple_integration_command_zset
  redis_simple_integration_command_hash
  redis_simple_integration_command_transaction
  PROPERTIES RESOURCE_LOCK redis_simple_port_8080
)
set_tests_properties(
  redis_simple_integration_server_lifecycle
  PROPERTIES RESOURCE_LOCK redis_simple_port_18080
)
set_tests_properties(
  redis_simple_integration_aof
  redis_simple_integration_aof_io_threads
  redis_simple_integration_aof_command_base
  PROPERTIES RESOURCE_LOCK redis_simple_port_18081
)
set_tests_properties(
  redis_simple_integration_rdb
  redis_simple_integration_rdb_io_threads
  PROPERTIES RESOURCE_LOCK redis_simple_port_18082
)

set(BENCHMARK_ENABLE_TESTING OFF CACHE BOOL "Disable benchmark's tests" FORCE)
add_subdirectory("third_party/benchmark")

redis_simple_collect_sources(REDIS_SIMPLE_BENCHMARK_SOURCES benchmarks)
# Replaces operator new and delete, so it is built only on request.
redis_simple_exclude_sources(REDIS_SIMPLE_BENCHMARK_SOURCES
  "/benchmarks/mimalloc_new_delete\\.cpp$")

redis_simple_add_executable(redis_simple_benchmarks ${REDIS_SIMPLE_BENCHMARK_SOURCES})
target_link_libraries(
  redis_simple_benchmarks
  PRIVATE
    redis_simple_core
    benchmark::benchmark
)
if(REDIS_SIMPLE_MIMALLOC_ALLOWED AND REDIS_SIMPLE_BENCHMARK_WITH_MIMALLOC)
  target_sources(redis_simple_benchmarks
    PRIVATE "${CMAKE_SOURCE_DIR}/benchmarks/mimalloc_new_delete.cpp")
  target_link_libraries(redis_simple_benchmarks PRIVATE mimalloc-static)
  redis_simple_export_new_and_delete(redis_simple_benchmarks)
endif()

if(REDIS_SIMPLE_BUILD_FUZZERS)
  if(NOT CMAKE_CXX_COMPILER_ID MATCHES "^(Apple)?Clang$")
    message(FATAL_ERROR "Fuzz targets require Clang or AppleClang")
  endif()

  # The server's core sources again, compiled with libFuzzer's coverage
  # instrumentation. It holds no fuzzing code of its own.
  add_library(
    redis_simple_core_instrumented
    STATIC
    ${REDIS_SIMPLE_CORE_SOURCES}
  )
  redis_simple_configure_target(redis_simple_core_instrumented)
  target_link_libraries(
    redis_simple_core_instrumented
    PUBLIC Threads::Threads
  )
  target_compile_options(
    redis_simple_core_instrumented
    PRIVATE
      -fsanitize=fuzzer-no-link,address,undefined
      -fno-omit-frame-pointer
  )

  # Adds the fuzzer executable `<name>_fuzzer` and a short fixed-seed run of
  # it as the test `redis_simple_fuzz_<name>`.
  function(redis_simple_add_fuzzer target source)
    string(REGEX REPLACE "_fuzzer$" "" fuzzed_name ${target})
    redis_simple_add_executable(${target} "${source}")
    target_compile_options(
      ${target}
      PRIVATE
        -fsanitize=fuzzer,address,undefined
        -fno-omit-frame-pointer
    )
    target_link_options(${target} PRIVATE -fsanitize=fuzzer,address,undefined)
    target_link_libraries(${target} PRIVATE redis_simple_core_instrumented)
    add_test(
      NAME redis_simple_fuzz_${fuzzed_name}
      COMMAND
        ${target}
        -runs=2000
        -max_len=4096
        -seed=1
        -timeout=5
    )
    set_tests_properties(
      redis_simple_fuzz_${fuzzed_name}
      PROPERTIES
        LABELS fuzz
        TIMEOUT 60
    )
  endfunction()

  set(
    REDIS_SIMPLE_FUZZ_TARGETS
    request_parser_fuzzer
    listpack_fuzzer
    quicklist_fuzzer
    list_fuzzer
    set_fuzzer
    hash_fuzzer
    zset_fuzzer
    dict_fuzzer
    skiplist_fuzzer
    intset_fuzzer
    handle_set_fuzzer
    dynamic_buffer_fuzzer
    reply_buffer_fuzzer
    db_fuzzer
    aof_fuzzer
    rdb_fuzzer
    event_loop_fuzzer
  )
  foreach(fuzz_target IN LISTS REDIS_SIMPLE_FUZZ_TARGETS)
    redis_simple_add_fuzzer(${fuzz_target} "fuzz/${fuzz_target}.cpp")
  endforeach()
  add_custom_target(redis_simple_fuzzers DEPENDS ${REDIS_SIMPLE_FUZZ_TARGETS})
endif()

# A test that hangs fails after five minutes, and ctest names it and prints
# its output, instead of holding its CI job until the job's own limit. The
# slowest takes about 11 seconds in CI, sanitizers and the BSDs included. A
# test that sets its own TIMEOUT, as the fuzz smoke runs do, keeps it.
get_property(redis_simple_test_names DIRECTORY PROPERTY TESTS)
foreach(test_name IN LISTS redis_simple_test_names)
  get_test_property(${test_name} TIMEOUT test_timeout)
  if(NOT test_timeout)
    set_tests_properties(${test_name} PROPERTIES TIMEOUT 300)
  endif()
endforeach()
