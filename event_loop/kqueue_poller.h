#ifndef REDIS_SIMPLE_EVENT_LOOP_KQUEUE_POLLER_H_
#define REDIS_SIMPLE_EVENT_LOOP_KQUEUE_POLLER_H_

// OpenBSD's <sys/event.h> uses types from <sys/types.h> without including
// it, so that comes first, as in Redis' ae_kqueue.c.
// clang-format off
#include <sys/types.h>
#include <sys/event.h>
// clang-format on

#include <memory>
#include <vector>

#include "event_loop/event_poller.h"

namespace redis_simple::event_loop {
class KqueuePoller final : public EventPoller {
 public:
  static std::unique_ptr<KqueuePoller> Create(int nevents);
  int AddEvent(int fd, int mask) override;
  int DeleteEvent(int fd, int mask) override;
  const std::vector<ReadyEvent>& Poll(struct timespec* timeout_spec) override;
  ~KqueuePoller() override;

 private:
  explicit KqueuePoller(int fd, int nevents);
  int kqueue_fd_;
  int nevents_;
  std::vector<struct kevent> events_;
  std::vector<ReadyEvent> ready_events_;
  // The registered mask of each descriptor, indexed by descriptor; 0 when
  // none. Descriptors are small and dense, so this needs no hashing.
  std::vector<int> masks_;
};
}  // namespace redis_simple::event_loop

#endif  // REDIS_SIMPLE_EVENT_LOOP_KQUEUE_POLLER_H_
