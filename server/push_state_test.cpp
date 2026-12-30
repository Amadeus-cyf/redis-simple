#include "server/push_state.h"

#include <gtest/gtest.h>

#include <array>
#include <cstddef>
#include <string>
#include <vector>

namespace erukv {
namespace {
std::vector<const PushState*> Listed(const OutputList& list) {
  std::vector<const PushState*> listed;
  for (const PushState* push = list.Front(); push != nullptr;
       push = push->next) {
    listed.push_back(push);
  }
  return listed;
}
}  // namespace

TEST(OutputListTest, HoldsAClientOnceInTheOrderItsOutputCame) {
  PushState a(nullptr);
  PushState b(nullptr);
  OutputList list;
  EXPECT_TRUE(list.Empty());
  list.Add(&a, 10);
  list.Add(&b, 20);
  list.Add(&a, 5);
  EXPECT_EQ(Listed(list), (std::vector<const PushState*>{&a, &b}));
  EXPECT_EQ(list.UntriedBytes(), 35);
  list.Remove(&a);
  EXPECT_EQ(list.UntriedBytes(), 20);
  // Listed again, it is last.
  list.Add(&a, 1);
  EXPECT_EQ(Listed(list), (std::vector<const PushState*>{&b, &a}));
  EXPECT_EQ(list.UntriedBytes(), 21);
}

TEST(OutputListTest, ClientsLeaveFromAnyPlace) {
  for (size_t leaving = 0; leaving < 3; ++leaving) {
    std::array<PushState, 3> clients{PushState(nullptr), PushState(nullptr),
                                     PushState(nullptr)};
    OutputList list;
    std::vector<const PushState*> expected;
    for (PushState& client : clients) {
      list.Add(&client, 1);
      if (&client != &clients[leaving]) {
        expected.push_back(&client);
      }
    }
    list.Remove(&clients[leaving]);
    // Leaving twice changes nothing.
    list.Remove(&clients[leaving]);
    EXPECT_EQ(Listed(list), expected);
    EXPECT_EQ(list.UntriedBytes(), 2);
    for (PushState& client : clients) {
      list.Remove(&client);
    }
    EXPECT_TRUE(list.Empty());
    EXPECT_EQ(list.UntriedBytes(), 0);
  }
}

TEST(FrameTest, SharesOnlyLargeBytesAndHasItsOwnId) {
  const Frame small(std::string(Frame::kMinSharedBytes - 1, 's'));
  const Frame large(std::string(Frame::kMinSharedBytes, 'l'));
  EXPECT_EQ(small.Shared(), nullptr);
  EXPECT_EQ(small.Bytes(), std::string(Frame::kMinSharedBytes - 1, 's'));
  ASSERT_NE(large.Shared(), nullptr);
  EXPECT_EQ(large.Bytes().data(), large.Shared()->data());
  EXPECT_EQ(large.Bytes().size(), Frame::kMinSharedBytes);
  EXPECT_NE(small.Id(), 0);
  EXPECT_NE(small.Id(), large.Id());
}
}  // namespace erukv
