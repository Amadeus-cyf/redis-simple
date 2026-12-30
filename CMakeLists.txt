cmake_minimum_required(VERSION 3.21)
project(erukv LANGUAGES C CXX)

option(ERUKV_WARNINGS_AS_ERRORS "Treat project warnings as errors" OFF)
option(ERUKV_BUILD_FUZZERS "Build Clang libFuzzer targets" OFF)
option(ERUKV_USE_MIMALLOC
  "Allocate the server's C++ objects with the bundled mimalloc" ON)
option(ERUKV_BENCHMARK_WITH_MIMALLOC
  "Build erukv_benchmarks with mimalloc, to compare allocators" OFF)
option(ERUKV_HASH_SEED_FROM_ENVIRONMENT
  "Measurement builds only: take the hash seed from ERUKV_HASH_SEED"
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

function(erukv_collect_sources out_var)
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

function(erukv_exclude_sources source_var)
  foreach(pattern IN LISTS ARGN)
    list(FILTER ${source_var} EXCLUDE REGEX "${pattern}")
  endforeach()
  set(${source_var} ${${source_var}} PARENT_SCOPE)
endfunction()

function(erukv_configure_target target)
  target_compile_features(${target} PRIVATE cxx_std_23)
  target_include_directories(${target} PRIVATE ${CMAKE_SOURCE_DIR})
  if(MSVC)
    target_compile_options(${target} PRIVATE /W4)
    if(ERUKV_WARNINGS_AS_ERRORS)
      target_compile_options(${target} PRIVATE /WX)
    endif()
  else()
    target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
    if(ERUKV_WARNINGS_AS_ERRORS)
      target_compile_options(${target} PRIVATE -Werror)
    endif()
  endif()
  if(TARGET spdlog::spdlog)
    target_compile_definitions(${target} PRIVATE ERUKV_USE_SPDLOG)
    target_link_libraries(${target} PRIVATE spdlog::spdlog)
  endif()
endfunction()

function(erukv_add_executable target)
  add_executable(${target} ${ARGN})
  erukv_configure_target(${target})
endfunction()

function(erukv_add_gtest_suite suite_name)
  add_test(
    NAME erukv_unit_${suite_name}
    COMMAND erukv_tests --gtest_filter=${suite_name}.*
  )
  set_tests_properties(erukv_unit_${suite_name} PROPERTIES LABELS unit)
endfunction()

erukv_collect_sources(ERUKV_CORE_SOURCES
  connection
  event_loop
  containers
  server
  data_types
  tcp
  utils
)
erukv_exclude_sources(ERUKV_CORE_SOURCES
  "_test\\.cpp$"
  "/server/main\\.cpp$"
)
# kqueue on macOS and the BSDs, epoll on Linux, as Redis' ae.c chooses.
if(CMAKE_SYSTEM_NAME MATCHES "^(Darwin|FreeBSD|OpenBSD|NetBSD|DragonFly)$")
  erukv_exclude_sources(ERUKV_CORE_SOURCES
    "/event_loop/epoll_poller\\.(cpp|h)$"
  )
elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
  erukv_exclude_sources(ERUKV_CORE_SOURCES
    "/event_loop/kqueue_poller\\.(cpp|h)$"
  )
else()
  message(FATAL_ERROR "Unsupported platform: ${CMAKE_SYSTEM_NAME}")
endif()

erukv_collect_sources(ERUKV_CLI_SOURCES cli)
erukv_exclude_sources(ERUKV_CLI_SOURCES "_test\\.cpp$")

add_library(erukv_core STATIC ${ERUKV_CORE_SOURCES})
erukv_configure_target(erukv_core)
if(ERUKV_HASH_SEED_FROM_ENVIRONMENT)
  target_compile_definitions(erukv_core
    PRIVATE ERUKV_HASH_SEED_FROM_ENVIRONMENT)
endif()
target_link_libraries(erukv_core PUBLIC Threads::Threads)

add_library(erukv_cli STATIC ${ERUKV_CLI_SOURCES})
erukv_configure_target(erukv_cli)
target_link_libraries(erukv_cli PRIVATE erukv_core)

erukv_add_executable(erukv "server/main.cpp")
target_link_libraries(erukv PRIVATE erukv_core)

# Sanitizers replace the allocator themselves, so their builds keep the
# default one.
string(FIND "${CMAKE_CXX_FLAGS}" "-fsanitize" ERUKV_SANITIZED)
set(ERUKV_MIMALLOC_ALLOWED OFF)
if(ERUKV_SANITIZED EQUAL -1)
  set(ERUKV_MIMALLOC_ALLOWED ON)
endif()
if(ERUKV_MIMALLOC_ALLOWED AND
   (ERUKV_USE_MIMALLOC OR ERUKV_BENCHMARK_WITH_MIMALLOC))
  # Static library only. Executables replace global operator new and delete
  # instead of overriding libc malloc, which works the same way on Linux and
  # macOS.
  set(MI_OVERRIDE OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_SHARED OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_OBJECT OFF CACHE BOOL "" FORCE)
  set(MI_BUILD_TESTS OFF CACHE BOOL "" FORCE)
  # mimalloc 3 keeps each page's 128-byte header in an array at the start of
  # the page's 256 MiB area, and never returns the array to the OS. Two
  # defaults of that layout cost memory here and are set back (measured on
  # Linux arm64 with mimalloc 3.7.1):
  # - MI_PAGE_META_IDX_MUL=5 spreads neighbouring pages' headers over the
  #   array, so 3,000 clients' first read buffers touched all 512 KiB of it:
  #   idle, the clients held 3,304 KiB where mimalloc 2 held 2,960. 1 keeps
  #   the headers in page order: 2,992 KiB.
  # - MI_PAGE_META_SMALL_IS_ALIGNED=1 also puts the header of a page of small
  #   blocks (up to 10 KiB) in front of its blocks, where a sized delete of
  #   up to 1 KiB finds it without the array. A 64 KiB page of 4 KiB blocks
  #   then holds 15, not 16: a key with a 4,095-byte value took 4,477 bytes
  #   where mimalloc 2 took 4,198. 0 takes 4,202.
  # mimalloc documents neither name (its MI_OPT_FREE_SMALL option, which sets
  # the second, is marked deprecated), so a version that renames one must
  # fail here instead of dropping the setting unnoticed.
  set(ERUKV_MIMALLOC_LAYOUT
      "MI_PAGE_META_IDX_MUL=1;MI_PAGE_META_SMALL_IS_ALIGNED=0")
  file(READ "third_party/mimalloc/include/mimalloc/config.h"
       ERUKV_MIMALLOC_CONFIG)
  foreach(definition IN LISTS ERUKV_MIMALLOC_LAYOUT)
    string(REGEX REPLACE "=.*" "" name "${definition}")
    string(FIND "${ERUKV_MIMALLOC_CONFIG}" "#if !defined(${name})"
           ERUKV_MIMALLOC_READS_NAME)
    if(ERUKV_MIMALLOC_READS_NAME EQUAL -1)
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
  set(ERUKV_MIMALLOC_DEFAULTS "MI_DEFAULT_PAGE_FULL_RETAIN=0")
  file(READ "third_party/mimalloc/src/util/options.c"
       ERUKV_MIMALLOC_OPTIONS)
  foreach(definition IN LISTS ERUKV_MIMALLOC_DEFAULTS)
    string(REGEX REPLACE "=.*" "" name "${definition}")
    string(FIND "${ERUKV_MIMALLOC_OPTIONS}" "#ifndef ${name}"
           ERUKV_MIMALLOC_READS_NAME)
    if(ERUKV_MIMALLOC_READS_NAME EQUAL -1)
      message(FATAL_ERROR
              "third_party/mimalloc no longer reads ${name}: find what "
              "replaced it, and measure the large-values workload again")
    endif()
  endforeach()
  set(MI_EXTRA_CPPDEFS
      "${ERUKV_MIMALLOC_LAYOUT};${ERUKV_MIMALLOC_DEFAULTS}"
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
function(erukv_export_new_and_delete target)
  if(APPLE)
    target_link_options(${target} PRIVATE
      "LINKER:-exported_symbol,__Znw*" "LINKER:-exported_symbol,__Zna*"
      "LINKER:-exported_symbol,__Zdl*" "LINKER:-exported_symbol,__Zda*")
  endif()
endfunction()

if(ERUKV_MIMALLOC_ALLOWED AND ERUKV_USE_MIMALLOC)
  target_link_libraries(erukv PRIVATE mimalloc-static)
  erukv_export_new_and_delete(erukv)
  target_compile_definitions(erukv PRIVATE ERUKV_USE_MIMALLOC)
endif()

add_subdirectory("third_party/googletest")
enable_testing()

erukv_collect_sources(ERUKV_UNIT_TEST_SOURCES
  cli
  connection
  event_loop
  containers
  server
  data_types
  tcp
  utils
)
list(FILTER ERUKV_UNIT_TEST_SOURCES INCLUDE REGEX "_test\\.cpp$")

erukv_add_executable(erukv_tests ${ERUKV_UNIT_TEST_SOURCES})
target_link_libraries(
  erukv_tests
  PRIVATE
    erukv_cli
    erukv_core
    GTest::gtest_main
)

erukv_add_gtest_suite(StringsTest)
erukv_add_gtest_suite(PosixTest)
erukv_add_gtest_suite(Crc64Test)
erukv_add_gtest_suite(LzfTest)
erukv_add_gtest_suite(RdbTest)
erukv_add_gtest_suite(RdbBackgroundSaveTest)
erukv_add_gtest_suite(DictStringTest)
erukv_add_gtest_suite(DictIntTest)
erukv_add_gtest_suite(DictResizePolicyTest)
erukv_add_gtest_suite(DictRehashSomeTest)
erukv_add_gtest_suite(DictRehashStepTest)
erukv_add_gtest_suite(HandleSetTest)
erukv_add_gtest_suite(CompactStringTest)
erukv_add_gtest_suite(DynamicBufferTest)
erukv_add_gtest_suite(DynamicBufferDeathTest)
erukv_add_gtest_suite(ReplyBufferDeathTest)
erukv_add_gtest_suite(LoopTest)
erukv_add_gtest_suite(IntsetTest)
erukv_add_gtest_suite(IntsetDeathTest)
erukv_add_gtest_suite(ListpackTest)
erukv_add_gtest_suite(ListpackReaderTest)
erukv_add_gtest_suite(WidenCompactBacklensTest)
erukv_add_gtest_suite(ListpackDeathTest)
erukv_add_gtest_suite(QuicklistTest)
erukv_add_gtest_suite(ReplyBufferTest)
erukv_add_gtest_suite(SkiplistTest)
erukv_add_gtest_suite(SkiplistDeathTest)
erukv_add_gtest_suite(CustomSkiplistTest)
erukv_add_gtest_suite(CommandTableTest)
erukv_add_gtest_suite(RedisDbTest)
erukv_add_gtest_suite(RedisObjectTest)
erukv_add_gtest_suite(RedisObjectDeathTest)
erukv_add_gtest_suite(ActiveExpireTest)
erukv_add_gtest_suite(AofTest)
erukv_add_gtest_suite(BackgroundJobsTest)
erukv_add_gtest_suite(BackgroundJobsForkTest)
erukv_add_gtest_suite(ManifestTest)
erukv_add_gtest_suite(IncrementalSyncTest)
erukv_add_gtest_suite(SnapshotSyncTest)
erukv_add_gtest_suite(ServerOptionsTest)
erukv_add_gtest_suite(ServerTest)
erukv_add_gtest_suite(IoThreadTest)
erukv_add_gtest_suite(IoThreadDeathTest)
erukv_add_gtest_suite(FrameTest)
erukv_add_gtest_suite(OutputListTest)
erukv_add_gtest_suite(SubscribersTest)
erukv_add_gtest_suite(PubSubTest)
erukv_add_gtest_suite(IdleClientSweeperTest)
erukv_add_gtest_suite(MemoryPurgerTest)
erukv_add_gtest_suite(ShutdownTest)
erukv_add_gtest_suite(MultiStateTest)
erukv_add_gtest_suite(ReplyTest)
erukv_add_gtest_suite(ReplyDeathTest)
erukv_add_gtest_suite(FloatsTest)
erukv_add_gtest_suite(IntegersTest)
erukv_add_gtest_suite(SipHashTest)
erukv_add_gtest_suite(SizeClassTest)
erukv_add_gtest_suite(SplitArgsTest)
erukv_add_gtest_suite(ListTest)
erukv_add_gtest_suite(ListEncodingTest)
erukv_add_gtest_suite(SetTest)
erukv_add_gtest_suite(SetAlgebraTest)
erukv_add_gtest_suite(SetDeathTest)
erukv_add_gtest_suite(HashTest)
erukv_add_gtest_suite(HashEncodingTest)
erukv_add_gtest_suite(ZSetListpackTest)
erukv_add_gtest_suite(ZSetSkiplistTest)
erukv_add_gtest_suite(ZSetSkiplistStandaloneTest)
erukv_add_gtest_suite(ZSetTest)
erukv_add_gtest_suite(ZSetEncodingTest)
erukv_add_gtest_suite(RespParserTest)
erukv_add_gtest_suite(ConnectionTest)
erukv_add_gtest_suite(ClientTest)
erukv_add_gtest_suite(ProtectedModeTest)
erukv_add_gtest_suite(RequestParserTest)
erukv_add_gtest_suite(TcpTest)

erukv_add_executable(erukv_integration_tcp_server "integration/tcp/server_test.cpp")
target_link_libraries(erukv_integration_tcp_server PRIVATE erukv_core)

erukv_add_executable(erukv_integration_tcp_client "integration/tcp/client_test.cpp")
target_link_libraries(erukv_integration_tcp_client PRIVATE erukv_core)

erukv_add_executable(
  erukv_integration_key_client
  "integration/commands/key_client_test.cpp"
)
target_link_libraries(erukv_integration_key_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_connection_client
  "integration/commands/connection_client_test.cpp"
)
target_link_libraries(erukv_integration_connection_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_string_client
  "integration/commands/string_client_test.cpp"
)
target_link_libraries(erukv_integration_string_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_set_client
  "integration/commands/set_client_test.cpp"
)
target_link_libraries(erukv_integration_set_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_list_client
  "integration/commands/list_client_test.cpp"
)
target_link_libraries(erukv_integration_list_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_zset_client
  "integration/commands/zset_client_test.cpp"
)
target_link_libraries(erukv_integration_zset_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_hash_client
  "integration/commands/hash_client_test.cpp"
)
target_link_libraries(erukv_integration_hash_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_transaction_client
  "integration/commands/transaction_client_test.cpp"
)
target_link_libraries(erukv_integration_transaction_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_aof_client
  "integration/aof_client_test.cpp"
)
target_link_libraries(erukv_integration_aof_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_rdb_client
  "integration/rdb_client_test.cpp"
)
target_link_libraries(erukv_integration_rdb_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_io_threads_client
  "integration/io_threads_client_test.cpp"
)
target_link_libraries(erukv_integration_io_threads_client PRIVATE erukv_cli)

erukv_add_executable(
  erukv_integration_pubsub_load
  "integration/pubsub_load_test.cpp"
)
target_link_libraries(
  erukv_integration_pubsub_load
  PRIVATE
    erukv_cli
    erukv_core
)

add_test(
  NAME erukv_integration_tcp
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_tcp.sh"
    $<TARGET_FILE:erukv_integration_tcp_server>
    $<TARGET_FILE:erukv_integration_tcp_client>
)

add_test(
  NAME erukv_integration_server_lifecycle
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_server_lifecycle_test.sh"
    $<TARGET_FILE:erukv>
)

# The test is its own server, on a port the system picks.
add_test(
  NAME erukv_integration_pubsub_load
  COMMAND
    erukv_integration_pubsub_load
    $<TARGET_FILE:erukv_pubsub_load>
)

foreach(variant IN ITEMS "" _io_threads _command_base)
  add_test(
    NAME erukv_integration_aof${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_aof_integration_test.sh"
      $<TARGET_FILE:erukv>
      $<TARGET_FILE:erukv_integration_aof_client>
  )
endforeach()
foreach(variant IN ITEMS "" _io_threads)
  add_test(
    NAME erukv_integration_rdb${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_rdb_integration_test.sh"
      $<TARGET_FILE:erukv>
      $<TARGET_FILE:erukv_integration_rdb_client>
  )
endforeach()
set_tests_properties(
  erukv_integration_rdb_io_threads
  PROPERTIES ENVIRONMENT "ERUKV_SERVER_ARGS=--io-threads 4"
)
# Rewrites fork while the I/O threads run, which the fork hooks pause.
set_tests_properties(
  erukv_integration_aof_io_threads
  PROPERTIES ENVIRONMENT "ERUKV_SERVER_ARGS=--io-threads 4"
)
# The base file as commands instead of Redis' default RDB preamble.
set_tests_properties(
  erukv_integration_aof_command_base
  PROPERTIES ENVIRONMENT "ERUKV_SERVER_ARGS=--aof-use-rdb-preamble no"
)

add_test(
  NAME erukv_integration_command_key
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_key_client>
)

add_test(
  NAME erukv_integration_command_connection
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_connection_client>
)

add_test(
  NAME erukv_integration_command_string
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_string_client>
)

add_test(
  NAME erukv_integration_command_set
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_set_client>
)

add_test(
  NAME erukv_integration_command_list
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_list_client>
)

add_test(
  NAME erukv_integration_command_zset
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_zset_client>
)

add_test(
  NAME erukv_integration_command_hash
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_hash_client>
)

add_test(
  NAME erukv_integration_command_transaction
  COMMAND
    /bin/sh
    "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
    $<TARGET_FILE:erukv>
    $<TARGET_FILE:erukv_integration_transaction_client>
)

# Many concurrent pipelined clients, against a server without I/O threads and
# one whose batches are large enough to share across them.
foreach(variant IN ITEMS plain io_threads)
  add_test(
    NAME erukv_integration_concurrent_clients_${variant}
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
      $<TARGET_FILE:erukv>
      $<TARGET_FILE:erukv_integration_io_threads_client>
  )
  set_tests_properties(
    erukv_integration_concurrent_clients_${variant}
    PROPERTIES
      LABELS integration
      RESOURCE_LOCK erukv_port_8080
  )
endforeach()
set_tests_properties(
  erukv_integration_concurrent_clients_io_threads
  PROPERTIES ENVIRONMENT "ERUKV_SERVER_ARGS=--io-threads 4"
)

# The command families again against a server with I/O threads, which defers
# every read and write to batches handled before the event loop waits.
foreach(family IN ITEMS key connection string set list zset hash transaction)
  add_test(
    NAME erukv_integration_command_${family}_io_threads
    COMMAND
      /bin/sh
      "${CMAKE_SOURCE_DIR}/scripts/run_integration_commands.sh"
      $<TARGET_FILE:erukv>
      $<TARGET_FILE:erukv_integration_${family}_client>
  )
  set_tests_properties(
    erukv_integration_command_${family}_io_threads
    PROPERTIES
      ENVIRONMENT "ERUKV_SERVER_ARGS=--io-threads 4"
      LABELS integration
      RESOURCE_LOCK erukv_port_8080
  )
endforeach()

set_tests_properties(
  erukv_integration_tcp
  erukv_integration_pubsub_load
  erukv_integration_server_lifecycle
  erukv_integration_aof
  erukv_integration_aof_io_threads
  erukv_integration_aof_command_base
  erukv_integration_rdb
  erukv_integration_rdb_io_threads
  erukv_integration_command_connection
  erukv_integration_command_key
  erukv_integration_command_string
  erukv_integration_command_set
  erukv_integration_command_list
  erukv_integration_command_zset
  erukv_integration_command_hash
  erukv_integration_command_transaction
  PROPERTIES
    LABELS integration
)
set_tests_properties(
  erukv_integration_tcp
  erukv_integration_command_connection
  erukv_integration_command_key
  erukv_integration_command_string
  erukv_integration_command_set
  erukv_integration_command_list
  erukv_integration_command_zset
  erukv_integration_command_hash
  erukv_integration_command_transaction
  PROPERTIES RESOURCE_LOCK erukv_port_8080
)
set_tests_properties(
  erukv_integration_server_lifecycle
  PROPERTIES RESOURCE_LOCK erukv_port_18080
)
set_tests_properties(
  erukv_integration_aof
  erukv_integration_aof_io_threads
  erukv_integration_aof_command_base
  PROPERTIES RESOURCE_LOCK erukv_port_18081
)
set_tests_properties(
  erukv_integration_rdb
  erukv_integration_rdb_io_threads
  PROPERTIES RESOURCE_LOCK erukv_port_18082
)

set(BENCHMARK_ENABLE_TESTING OFF CACHE BOOL "Disable benchmark's tests" FORCE)
add_subdirectory("third_party/benchmark")

erukv_collect_sources(ERUKV_BENCHMARK_SOURCES benchmarks)
# The first replaces operator new and delete, so it is built only on request.
# The second is a program of its own, below.
erukv_exclude_sources(ERUKV_BENCHMARK_SOURCES
  "/benchmarks/mimalloc_new_delete\\.cpp$"
  "/benchmarks/pubsub_load\\.cpp$"
)

erukv_add_executable(erukv_benchmarks ${ERUKV_BENCHMARK_SOURCES})
target_link_libraries(
  erukv_benchmarks
  PRIVATE
    erukv_core
    benchmark::benchmark
)
if(ERUKV_MIMALLOC_ALLOWED AND ERUKV_BENCHMARK_WITH_MIMALLOC)
  target_sources(erukv_benchmarks
    PRIVATE "${CMAKE_SOURCE_DIR}/benchmarks/mimalloc_new_delete.cpp")
  target_link_libraries(erukv_benchmarks PRIVATE mimalloc-static)
  erukv_export_new_and_delete(erukv_benchmarks)
endif()

# Drives a running server, this one or Redis, through a pub/sub case.
erukv_add_executable(erukv_pubsub_load "benchmarks/pubsub_load.cpp")
target_link_libraries(erukv_pubsub_load PRIVATE erukv_cli erukv_core)

if(ERUKV_BUILD_FUZZERS)
  if(NOT CMAKE_CXX_COMPILER_ID MATCHES "^(Apple)?Clang$")
    message(FATAL_ERROR "Fuzz targets require Clang or AppleClang")
  endif()

  # The server's core sources again, compiled with libFuzzer's coverage
  # instrumentation. It holds no fuzzing code of its own.
  add_library(
    erukv_core_instrumented
    STATIC
    ${ERUKV_CORE_SOURCES}
  )
  erukv_configure_target(erukv_core_instrumented)
  target_link_libraries(
    erukv_core_instrumented
    PUBLIC Threads::Threads
  )
  target_compile_options(
    erukv_core_instrumented
    PRIVATE
      -fsanitize=fuzzer-no-link,address,undefined
      -fno-omit-frame-pointer
  )

  # Adds the fuzzer executable `<name>_fuzzer` and a short fixed-seed run of
  # it as the test `erukv_fuzz_<name>`.
  function(erukv_add_fuzzer target source)
    string(REGEX REPLACE "_fuzzer$" "" fuzzed_name ${target})
    erukv_add_executable(${target} "${source}")
    target_compile_options(
      ${target}
      PRIVATE
        -fsanitize=fuzzer,address,undefined
        -fno-omit-frame-pointer
    )
    target_link_options(${target} PRIVATE -fsanitize=fuzzer,address,undefined)
    target_link_libraries(${target} PRIVATE erukv_core_instrumented)
    add_test(
      NAME erukv_fuzz_${fuzzed_name}
      COMMAND
        ${target}
        -runs=2000
        -max_len=4096
        -seed=1
        -timeout=5
    )
    set_tests_properties(
      erukv_fuzz_${fuzzed_name}
      PROPERTIES
        LABELS fuzz
        TIMEOUT 60
    )
  endfunction()

  set(
    ERUKV_FUZZ_TARGETS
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
  foreach(fuzz_target IN LISTS ERUKV_FUZZ_TARGETS)
    erukv_add_fuzzer(${fuzz_target} "fuzz/${fuzz_target}.cpp")
  endforeach()
  add_custom_target(erukv_fuzzers DEPENDS ${ERUKV_FUZZ_TARGETS})
endif()

# A test that hangs fails after five minutes, and ctest names it and prints
# its output, instead of holding its CI job until the job's own limit. The
# slowest takes about 11 seconds in CI, sanitizers and the BSDs included. A
# test that sets its own TIMEOUT, as the fuzz smoke runs do, keeps it.
get_property(erukv_test_names DIRECTORY PROPERTY TESTS)
foreach(test_name IN LISTS erukv_test_names)
  get_test_property(${test_name} TIMEOUT test_timeout)
  if(NOT test_timeout)
    set_tests_properties(${test_name} PROPERTIES TIMEOUT 300)
  endif()
endforeach()
