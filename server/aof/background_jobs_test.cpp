#include "server/aof/background_jobs.h"

#include <execinfo.h>
#include <fcntl.h>
#include <sys/wait.h>
#include <unistd.h>

#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "gtest/gtest.h"
#include "server/aof/file_ops.h"
#include "utils/posix.h"

namespace redis_simple::aof {
namespace {
// Real system calls, except that closes and deletions can be held back the
// way a slow disk holds them.
class SlowFileOps final : public FileOps {
 public:
  ssize_t Write(int fd, const void* data, size_t size) override {
    return write(fd, data, size);
  }
  ssize_t WriteVector(int fd, const iovec* blocks, int count) override {
    return writev(fd, blocks, count);
  }
  int Sync(int fd) override {
    {
      const std::scoped_lock lock(mutex_);
      synced_.push_back(fd);
    }
    changed_.notify_all();
    return fsync(fd);
  }
  int Rename(const char* source, const char* destination) override {
    return rename(source, destination);
  }
  int Close(int fd) override {
    WaitWhileHeld();
    return close(fd);
  }
  int Unlink(const char* path) override {
    WaitWhileHeld();
    return unlink(path);
  }

  // Releases the hold when it is destroyed.
  class [[nodiscard]] HoldGuard final {
   public:
    explicit HoldGuard(SlowFileOps* file_ops) : file_ops_(file_ops) {}
    HoldGuard(const HoldGuard&) = delete;
    HoldGuard& operator=(const HoldGuard&) = delete;
    HoldGuard(HoldGuard&&) = delete;
    HoldGuard& operator=(HoldGuard&&) = delete;
    ~HoldGuard() { file_ops_->Release(); }

   private:
    SlowFileOps* file_ops_;
  };

  // Closes and deletions block from now until Release(), or until the
  // returned guard is destroyed. Declare the guard after the BackgroundJobs
  // it holds up: a failed ASSERT_* returns before the test calls Release(),
  // and ~BackgroundJobs waits for the held job, so the guard, destroyed
  // first, has to release it. TearDown runs too late, after the test's
  // locals are gone.
  HoldGuard Hold() {
    const std::scoped_lock lock(mutex_);
    held_ = true;
    return HoldGuard(this);
  }
  void Release() {
    {
      const std::scoped_lock lock(mutex_);
      held_ = false;
    }
    changed_.notify_all();
  }
  // Waits for a close or deletion to block. False if none did in time.
  bool WaitForBlockedJob() {
    std::unique_lock<std::mutex> lock(mutex_);
    return changed_.wait_for(lock, kTimeout, [this] { return blocked_ > 0; });
  }
  // Waits until `count` syncs have run. False if they did not in time.
  bool WaitForSyncs(size_t count) {
    std::unique_lock<std::mutex> lock(mutex_);
    return changed_.wait_for(lock, kTimeout,
                             [&] { return synced_.size() >= count; });
  }
  std::vector<int> Synced() {
    const std::scoped_lock lock(mutex_);
    return synced_;
  }
  int Blocked() {
    const std::scoped_lock lock(mutex_);
    return blocked_;
  }

 private:
  static constexpr std::chrono::seconds kTimeout{10};

  void WaitWhileHeld() {
    std::unique_lock<std::mutex> lock(mutex_);
    if (!held_) {
      return;
    }
    ++blocked_;
    changed_.notify_all();
    changed_.wait(lock, [this] { return !held_; });
    --blocked_;
  }

  std::mutex mutex_;
  std::condition_variable changed_;
  bool held_{false};
  int blocked_{0};
  std::vector<int> synced_;
};

class BackgroundJobsTest : public testing::Test {
 protected:
  void SetUp() override {
    std::string name =
        (std::filesystem::temp_directory_path() / "background-jobs-XXXXXX")
            .string();
    ASSERT_NE(mkdtemp(name.data()), nullptr);
    directory_ = name;
  }
  void TearDown() override { std::filesystem::remove_all(directory_); }

  [[nodiscard]] std::string Path(const std::string& name) const {
    return (directory_ / name).string();
  }
  // Creates the file and returns a descriptor open on it.
  [[nodiscard]] int Open(const std::string& name) const {
    return OpenFile(Path(name), O_WRONLY | O_CREAT, 0644);
  }
  static bool IsOpen(int fd) { return fcntl(fd, F_GETFD) != -1; }

  SlowFileOps* FileOps() { return &file_ops_; }

 private:
  SlowFileOps file_ops_;
  std::filesystem::path directory_;
};

TEST_F(BackgroundJobsTest, SyncsInOrderAndClosesWhenAsked) {
  BackgroundJobs jobs(FileOps());
  ASSERT_TRUE(jobs.Start());
  const int kept = Open("kept");
  const int closed = Open("closed");
  ASSERT_GE(kept, 0);
  ASSERT_GE(closed, 0);

  jobs.QueueFsync(kept, false);
  jobs.QueueFsync(closed, true);
  jobs.QueueFsync(kept, false);
  jobs.WaitUntilIdle();

  EXPECT_EQ(FileOps()->Synced(), (std::vector<int>{kept, closed, kept}));
  EXPECT_EQ(jobs.PendingFsyncs(), 0U);
  EXPECT_FALSE(jobs.FsyncFailed());
  EXPECT_TRUE(IsOpen(kept));
  EXPECT_FALSE(IsOpen(closed));
  close(kept);
}

TEST_F(BackgroundJobsTest, SlowCloseDoesNotDelayALaterSync) {
  BackgroundJobs jobs(FileOps());
  ASSERT_TRUE(jobs.Start());
  const int old_file = Open("old");
  const int new_file = Open("new");
  ASSERT_GE(old_file, 0);
  ASSERT_GE(new_file, 0);

  // What switching to a new AOF file queues: sync and close the old one,
  // then the every-second sync of the new one.
  const auto hold = FileOps()->Hold();
  jobs.QueueFsync(old_file, true);
  ASSERT_TRUE(FileOps()->WaitForBlockedJob());
  const auto queued = std::chrono::steady_clock::now();
  jobs.QueueFsync(new_file, false);
  ASSERT_TRUE(FileOps()->WaitForSyncs(2));
  while (jobs.PendingFsyncs() != 0) {
    std::this_thread::yield();
  }
  const auto waited = std::chrono::steady_clock::now() - queued;
  RecordProperty(
      "sync_wait_microseconds",
      std::to_string(
          std::chrono::duration_cast<std::chrono::microseconds>(waited)
              .count()));

  // The close is still stuck, and the sync finished without it.
  EXPECT_EQ(FileOps()->Blocked(), 1);
  EXPECT_TRUE(IsOpen(old_file));
  EXPECT_EQ(FileOps()->Synced(), (std::vector<int>{old_file, new_file}));

  FileOps()->Release();
  jobs.WaitUntilIdle();
  EXPECT_FALSE(IsOpen(old_file));
  close(new_file);
}

TEST_F(BackgroundJobsTest, SlowDeletionDoesNotDelayASync) {
  BackgroundJobs jobs(FileOps());
  ASSERT_TRUE(jobs.Start());
  const int file = Open("file");
  ASSERT_GE(file, 0);
  std::ofstream(Path("history")) << "old";

  const auto hold = FileOps()->Hold();
  jobs.QueueDeletion(Path("history"));
  ASSERT_TRUE(FileOps()->WaitForBlockedJob());
  jobs.QueueFsync(file, false);
  ASSERT_TRUE(FileOps()->WaitForSyncs(1));
  while (jobs.PendingFsyncs() != 0) {
    std::this_thread::yield();
  }
  EXPECT_EQ(FileOps()->Blocked(), 1);
  EXPECT_TRUE(std::filesystem::exists(Path("history")));

  FileOps()->Release();
  jobs.WaitUntilIdle();
  EXPECT_FALSE(std::filesystem::exists(Path("history")));
  close(file);
}

TEST_F(BackgroundJobsTest, ClosesEveryFileHandedOverWhileOneCloseIsStuck) {
  BackgroundJobs jobs(FileOps());
  ASSERT_TRUE(jobs.Start());
  constexpr int kFiles = 64;
  std::vector<int> files;
  for (int index = 0; index < kFiles; ++index) {
    files.push_back(Open("file-" + std::to_string(index)));
    ASSERT_GE(files.back(), 0);
  }

  const auto hold = FileOps()->Hold();
  for (const int fd : files) {
    jobs.QueueFsync(fd, true);
  }
  ASSERT_TRUE(FileOps()->WaitForSyncs(kFiles));
  FileOps()->Release();
  jobs.WaitUntilIdle();

  for (const int fd : files) {
    EXPECT_FALSE(IsOpen(fd));
  }
}

TEST_F(BackgroundJobsTest, DeletesFilesAndLongPathsAtOnce) {
  BackgroundJobs jobs(FileOps());
  ASSERT_TRUE(jobs.Start());
  std::ofstream(Path("first")) << "1";
  std::ofstream(Path("second")) << "2";
  jobs.QueueDeletion(Path("first"));
  jobs.QueueDeletion(Path("second"));
  // Too long for the thread's buffer, so it is tried, and fails, right here.
  jobs.QueueDeletion(std::string(5000, 'x'));
  jobs.WaitUntilIdle();
  EXPECT_FALSE(std::filesystem::exists(Path("first")));
  EXPECT_FALSE(std::filesystem::exists(Path("second")));
}

// DIAGNOSTIC ONLY: a child that has not finished in 1 s says which step it
// is in, and goes on waiting there so the parent can look at it.
volatile sig_atomic_t g_diag_stage = 0;
void DiagStuckChild(int /*signal*/) {
  char message[] = "\nDIAG fork-test child stuck after 1 s in step 0\n";
  message[sizeof(message) - 3] = static_cast<char>('0' + g_diag_stage);
  static_cast<void>(write(2, message, sizeof(message) - 1));
}

// DIAGNOSTIC ONLY: what the system says a stuck child is doing.
void DiagInspectChild(pid_t child) {
  std::array<char, 2048> command{};
  const int pid = static_cast<int>(child);
  std::snprintf(
      command.data(), command.size(),
      "exec 2>&1; echo; echo 'DIAG ps of the stuck child %d:'; "
      "ps -H -o pid,tid,stat,wchan,pcpu,time,args -p %d; "
      "echo 'DIAG system calls of the stuck child in one second:'; "
      "rm -f diag-ktrace.%d; ktrace -f diag-ktrace.%d -p %d; sleep 1; "
      "ktrace -c -f diag-ktrace.%d -p %d; "
      "kdump -f diag-ktrace.%d | awk '{print $3, $4}' | sort | uniq -c | "
      "sort -rn | head -8; echo 'DIAG first lines of that trace:'; "
      "kdump -f diag-ktrace.%d | head -12; rm -f diag-ktrace.%d; "
      "echo 'DIAG debugger:'; "
      "if command -v egdb > /dev/null; then "
      "egdb -p %d -batch -ex 'info threads' -ex 'thread apply all bt' "
      "< /dev/null | tail -60; "
      "elif command -v lldb > /dev/null; then "
      "lldb -p %d --batch -o 'thread backtrace all' < /dev/null | tail -60; "
      "else echo 'no debugger installed'; fi; echo 'DIAG end'",
      pid, pid, pid, pid, pid, pid, pid, pid, pid, pid, pid, pid);
  // NOLINTNEXTLINE(concurrency-mt-unsafe,cert-env33-c)
  static_cast<void>(std::system(command.data()));
}

// Whether `child` exits with status 0 before `timeout`. One that does not
// is killed.
bool ExitsCleanly(pid_t child, std::chrono::seconds timeout) {
  const auto deadline = std::chrono::steady_clock::now() + timeout;
  const auto inspect_at =
      std::chrono::steady_clock::now() + std::chrono::seconds(3);
  bool inspected = false;
  int status = 0;
  while (utils::WaitForChild(child, &status, WNOHANG) == 0) {
    // NOLINTNEXTLINE(concurrency-mt-unsafe)
    if (!inspected && std::getenv("DIAG_INSPECT_CHILD") != nullptr &&
        std::chrono::steady_clock::now() >= inspect_at) {
      inspected = true;
      DiagInspectChild(child);
    }
    if (std::chrono::steady_clock::now() >= deadline) {
      kill(child, SIGKILL);
      utils::WaitForChild(child, &status, 0);
      return false;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
  }
  return WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

// A rewrite or a background save may fork as soon as Start returns. A
// thread still starting then holds locks of libc or of the C++ runtime,
// and the child, which has no such thread, waits for them forever. On
// OpenBSD 8.0 that was the lock that guards a mutex's first use.
TEST_F(BackgroundJobsTest, AChildForkedRightAfterStartCanTakeItsFirstLock) {
  constexpr int kForks = 100;
  for (int fork_number = 0; fork_number < kForks; ++fork_number) {
    BackgroundJobs jobs(FileOps());
    ASSERT_TRUE(jobs.Start());
    const pid_t child = fork();
    ASSERT_GE(child, 0);
    if (child == 0) {
      signal(SIGALRM, DiagStuckChild);
      alarm(1);
      // As a saving child does first: allocate, and lock a mutex that no
      // thread has locked.
      g_diag_stage = 1;
      const auto first_use = std::make_unique<std::mutex>();
      g_diag_stage = 2;
      // NOLINTNEXTLINE(concurrency-mt-unsafe)
      while (std::getenv("DIAG_FAKE_STUCK") != nullptr) {
        pause();
      }
      first_use->lock();
      g_diag_stage = 3;
      first_use->unlock();
      g_diag_stage = 4;
      _exit(0);
    }
    ASSERT_TRUE(ExitsCleanly(child, std::chrono::seconds(20)))
        << "the child of fork " << fork_number << " did not exit";
  }
}

TEST_F(BackgroundJobsTest, StopRunsTheJobsWhenTheThreadsNeverStarted) {
  BackgroundJobs jobs(FileOps());
  const int kept = Open("kept");
  const int closed = Open("closed");
  ASSERT_GE(kept, 0);
  ASSERT_GE(closed, 0);
  std::ofstream(Path("history")) << "old";

  jobs.QueueFsync(kept, false);
  jobs.QueueFsync(closed, true);
  jobs.QueueDeletion(Path("history"));
  EXPECT_EQ(jobs.PendingFsyncs(), 1U);
  jobs.Stop();

  EXPECT_EQ(FileOps()->Synced(), (std::vector<int>{kept, closed}));
  EXPECT_EQ(jobs.PendingFsyncs(), 0U);
  EXPECT_TRUE(IsOpen(kept));
  EXPECT_FALSE(IsOpen(closed));
  EXPECT_FALSE(std::filesystem::exists(Path("history")));
  close(kept);
}

TEST_F(BackgroundJobsTest, StopFinishesWhatIsQueued) {
  const int closed = Open("closed");
  ASSERT_GE(closed, 0);
  std::ofstream(Path("history")) << "old";
  {
    BackgroundJobs jobs(FileOps());
    ASSERT_TRUE(jobs.Start());
    jobs.QueueFsync(closed, true);
    jobs.QueueDeletion(Path("history"));
  }
  EXPECT_FALSE(IsOpen(closed));
  EXPECT_FALSE(std::filesystem::exists(Path("history")));
}
}  // namespace
}  // namespace redis_simple::aof
