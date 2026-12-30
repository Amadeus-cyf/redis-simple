#include "cli/resp_parser.h"

#include <gtest/gtest.h>

#include <cstddef>
#include <string>
#include <string_view>
#include <vector>

namespace erukv::cli::resp_parser {
namespace {
std::ptrdiff_t ParseBytes(std::string_view response,
                          std::vector<std::string>& reply) {
  const ParseResult result = Parse(response, reply);
  return result.status == ParseStatus::kComplete
             ? static_cast<std::ptrdiff_t>(result.consumed)
             : -1;
}
}  // namespace

TEST(RespParserTest, ParseString) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes("+OK\r\n", reply), 5);
  ASSERT_EQ(reply.back(), "OK");
  ASSERT_EQ(ParseBytes("+123_string\r\n", reply), 13);
  ASSERT_EQ(reply.back(), "123_string");
  ASSERT_EQ(ParseBytes("+\r\n", reply), 3);
  ASSERT_EQ(reply.back(), "");
  ASSERT_EQ(ParseBytes("+OK", reply), -1);
  ASSERT_EQ(ParseBytes("+hello\n\r\n", reply), 9);
  ASSERT_EQ(reply.back(), "hello\n");
}

TEST(RespParserTest, DistinguishesIncompleteAndInvalidFrames) {
  std::vector<std::string> reply;

  EXPECT_EQ(Parse("*2\r\n$3\r\none\r\n", reply).status,
            ParseStatus::kIncomplete);
  EXPECT_TRUE(reply.empty());
  EXPECT_EQ(Parse("$3\r\noneXX", reply).status, ParseStatus::kInvalid);
  EXPECT_TRUE(reply.empty());
}

TEST(RespParserTest, ParseBulkString) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes("$5\r\nhello\r\n", reply), 11);
  ASSERT_EQ(reply.back(), "hello");
  ASSERT_EQ(ParseBytes("$7\r\nhello\r\n\r\n", reply), 13);
  ASSERT_EQ(reply.back(), "hello\r\n");
  ASSERT_EQ(ParseBytes("$5\r\n", reply), -1);
  ASSERT_EQ(ParseBytes("$5hello\r\n", reply), -1);
  ASSERT_EQ(ParseBytes("$5\r\nhello", reply), -1);
  ASSERT_EQ(ParseBytes("$\r\n\r\n", reply), -1);
  ASSERT_EQ(ParseBytes("$6\r\nhello\n\r\n", reply), 12);
  ASSERT_EQ(reply.back(), "hello\n");
  ASSERT_EQ(ParseBytes("$15\r\nhello_hello_hel\r\n\r\n\r\n", reply), 22);
  ASSERT_EQ(reply.back(), "hello_hello_hel");
  ASSERT_EQ(ParseBytes("$-1\r\n", reply), 5);
  ASSERT_EQ(reply.back(), "(nil)");
}

TEST(RespParserTest, ParseInt64) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes(":123456\r\n", reply), 9);
  ASSERT_EQ(reply.back(), "123456");
  ASSERT_EQ(ParseBytes(":+1234567\r\n", reply), 11);
  ASSERT_EQ(reply.back(), "1234567");
  ASSERT_EQ(ParseBytes(":-123456\r\n", reply), 10);
  ASSERT_EQ(reply.back(), "-123456");
  ASSERT_EQ(ParseBytes(":--123456\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(":\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(":+\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(":123456", reply), -1);
}

TEST(RespParserTest, ParseArray) {
  // Base
  std::vector<std::string> reply1;
  const std::string& s1 =
      "*5\r\n+key1\r\n$5\r\nhello\r\n$7\r\nhello\r\n\r\n:123456\r\n:-12345\r\n";
  ASSERT_EQ(ParseBytes(s1, reply1), s1.size());
  ASSERT_EQ(reply1, std::vector<std::string>({"key1", "hello", "hello\r\n",
                                              "123456", "-12345", "\n"}));
  // Empty array
  std::vector<std::string> reply2;
  const std::string& s2 = "*0\r\n";
  ASSERT_EQ(ParseBytes(s2, reply2), 4);
  ASSERT_EQ(reply2, std::vector<std::string>({"\n"}));
  ASSERT_EQ(ParseBytes("*\r\n", reply2), -1);
  // Nested array
  std::vector<std::string> reply3;
  const std::string& s3 =
      "*3\r\n*5\r\n+key1\r\n$5\r\nhello\r\n$7\r\nhello\r\n\r\n:123456\r\n:-"
      "12345\r\n*0\r\n*3\r\n+key2\r\n$7\r\nhello\r\n\r\n:123456\r\n";
  ASSERT_EQ(ParseBytes(s3, reply3), s3.size());
  ASSERT_EQ(reply3, std::vector<std::string>(
                        {"key1", "hello", "hello\r\n", "123456", "-12345", "\n",
                         "\n", "key2", "hello\r\n", "123456", "\n", "\n"}));
  // Multi-digit array lengths should consume every digit in the length header.
  std::vector<std::string> reply4;
  const std::string& s4 =
      "*10\r\n:0\r\n:1\r\n:2\r\n:3\r\n:4\r\n:5\r\n:6\r\n:7\r\n:8\r\n:9\r\n";
  ASSERT_EQ(ParseBytes(s4, reply4), s4.size());
  ASSERT_EQ(reply4, std::vector<std::string>({"0", "1", "2", "3", "4", "5", "6",
                                              "7", "8", "9", "\n"}));
}

TEST(RespParserTest, ParseMap) {
  std::vector<std::string> reply;
  constexpr std::string_view kResponse =
      "%2\r\n$6\r\nserver\r\n$5\r\nerukv\r\n$5\r\nproto\r\n:3\r\n";

  ASSERT_EQ(ParseBytes(kResponse, reply), kResponse.size());
  EXPECT_EQ(reply,
            std::vector<std::string>({"server", "erukv", "proto", "3", "\n"}));
}

TEST(RespParserTest, ParseSet) {
  std::vector<std::string> reply;
  constexpr std::string_view kResponse = "~2\r\n$3\r\none\r\n$3\r\ntwo\r\n";

  ASSERT_EQ(ParseBytes(kResponse, reply), kResponse.size());
  EXPECT_EQ(reply, std::vector<std::string>({"one", "two", "\n"}));
}

// The pushes below are as Redis 8.12.2 sent them.
TEST(RespParserTest, ParsePush) {
  std::vector<std::string> reply;
  constexpr std::string_view kMessage =
      ">3\r\n$7\r\nmessage\r\n$4\r\nnews\r\n$5\r\nhello\r\n";

  ASSERT_EQ(ParseBytes(kMessage, reply), kMessage.size());
  EXPECT_EQ(reply,
            std::vector<std::string>({"message", "news", "hello", "\n"}));

  // UNSUBSCRIBE without a channel to leave.
  reply.clear();
  constexpr std::string_view kNoChannel =
      ">3\r\n$11\r\nunsubscribe\r\n_\r\n:0\r\n";
  ASSERT_EQ(ParseBytes(kNoChannel, reply), kNoChannel.size());
  EXPECT_EQ(reply,
            std::vector<std::string>({"unsubscribe", "(nil)", "0", "\n"}));

  // Only arrays have a null form.
  EXPECT_EQ(Parse(">-1\r\n", reply).status, ParseStatus::kInvalid);
  EXPECT_EQ(Parse(">\r\n", reply).status, ParseStatus::kInvalid);
}

TEST(RespParserTest, WaitsForTheRestOfAPushSplitAtAnyByte) {
  constexpr std::string_view kPush =
      ">4\r\n$8\r\npmessage\r\n$2\r\nn*\r\n$4\r\nnews\r\n$1\r\nm\r\n";
  for (size_t length = 0; length < kPush.size(); ++length) {
    std::vector<std::string> reply = {"before"};
    const ParseResult result = Parse(kPush.substr(0, length), reply);
    EXPECT_EQ(result.status, ParseStatus::kIncomplete) << length;
    EXPECT_EQ(result.consumed, 0) << length;
    EXPECT_EQ(reply, std::vector<std::string>({"before"})) << length;
  }
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes(kPush, reply), kPush.size());
  EXPECT_EQ(reply,
            std::vector<std::string>({"pmessage", "n*", "news", "m", "\n"}));
}

TEST(RespParserTest, ParseNestedPush) {
  // An array in a push: the keys CLIENT TRACKING invalidates.
  std::vector<std::string> reply;
  constexpr std::string_view kInvalidate =
      ">2\r\n$10\r\ninvalidate\r\n*1\r\n$1\r\nk\r\n";
  ASSERT_EQ(ParseBytes(kInvalidate, reply), kInvalidate.size());
  EXPECT_EQ(reply, std::vector<std::string>({"invalidate", "k", "\n", "\n"}));

  // A push in an array: EXEC of SUBSCRIBE b, PUBLISH b x and PING. The
  // client's own message comes after it.
  reply.clear();
  constexpr std::string_view kExec =
      "*3\r\n>3\r\n$9\r\nsubscribe\r\n$1\r\nb\r\n:3\r\n:1\r\n+PONG\r\n";
  constexpr std::string_view kMessage =
      ">3\r\n$7\r\nmessage\r\n$1\r\nb\r\n$1\r\nx\r\n";
  const std::string input = std::string(kExec) + std::string(kMessage);
  ASSERT_EQ(ParseBytes(input, reply), kExec.size());
  EXPECT_EQ(reply, std::vector<std::string>(
                       {"subscribe", "b", "3", "\n", "1", "PONG", "\n"}));
}

TEST(RespParserTest, ParsePushesBetweenReplies) {
  // The replies to GET k, PUBLISH news hello and PING of a subscriber.
  constexpr std::string_view kStream =
      "_\r\n:1\r\n>3\r\n$7\r\nmessage\r\n$4\r\nnews\r\n$5\r\nhello\r\n"
      "+PONG\r\n";
  const std::vector<std::vector<std::string>> expected = {
      {"(nil)"}, {"1"}, {"message", "news", "hello", "\n"}, {"PONG"}};
  std::string_view rest = kStream;
  for (const std::vector<std::string>& values : expected) {
    std::vector<std::string> reply;
    const ParseResult result = Parse(rest, reply);
    ASSERT_EQ(result.status, ParseStatus::kComplete);
    EXPECT_EQ(reply, values);
    rest.remove_prefix(result.consumed);
  }
  EXPECT_TRUE(rest.empty());
}

TEST(RespParserTest, ParseNullArray) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes("*-1\r\n", reply), 5);
  ASSERT_EQ(reply.back(), "(nil)");
  ASSERT_EQ(ParseBytes("~-1\r\n", reply), -1);
}

TEST(RespParserTest, ParseNull) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes("_\r\n", reply), 3);
  ASSERT_EQ(reply.back(), "(nil)");
  ASSERT_EQ(ParseBytes("_123\r\n", reply), -1);
}

TEST(RespParserTest, ParsesInfinitiesAndNotANumber) {
  // As a RESP3 ZSCORE of an infinite score arrives.
  for (const std::string_view text : {"inf", "-inf", "nan"}) {
    std::vector<std::string> reply;
    const std::string response = "," + std::string(text) + "\r\n";
    const ParseResult result = Parse(response, reply);
    ASSERT_EQ(result.status, ParseStatus::kComplete);
    EXPECT_EQ(result.consumed, response.size());
    ASSERT_EQ(reply.size(), 1);
    EXPECT_EQ(reply.back(), text);
  }
  std::vector<std::string> reply;
  EXPECT_EQ(Parse(",infinity\r\n", reply).status, ParseStatus::kInvalid);
}

TEST(RespParserTest, ParseFloat) {
  std::vector<std::string> reply;
  ASSERT_EQ(ParseBytes(",123.000002300000\r\n", reply), 19);
  ASSERT_EQ(reply.back(), "123.0000023");
  ASSERT_EQ(ParseBytes(",-123.000230000\r\n", reply), 17);
  ASSERT_EQ(reply.back(), "-123.00023");
  ASSERT_EQ(ParseBytes(",123.456e12\r\n", reply), 13);
  ASSERT_EQ(reply.back(), "123.456e12");
  ASSERT_EQ(ParseBytes(",-123.456e12\r\n", reply), 14);
  ASSERT_EQ(reply.back(), "-123.456e12");
  ASSERT_EQ(ParseBytes(",-123.456e-12\r\n", reply), 15);
  ASSERT_EQ(reply.back(), "-123.456e-12");
  ASSERT_EQ(ParseBytes(",.456\r\n", reply), 7);
  ASSERT_EQ(reply.back(), "0.456");
  ASSERT_EQ(ParseBytes(",0.4567\r\n", reply), 9);
  ASSERT_EQ(reply.back(), "0.4567");
  ASSERT_EQ(ParseBytes(",.456e12\r\n", reply), 10);
  ASSERT_EQ(reply.back(), "0.456e12");
  ASSERT_EQ(ParseBytes(",+123.456e+4567\r\n", reply), 17);
  ASSERT_EQ(reply.back(), "123.456e4567");
  ASSERT_EQ(ParseBytes(",+123.456e-4567\r\n", reply), 17);
  ASSERT_EQ(reply.back(), "123.456e-4567");
  ASSERT_EQ(ParseBytes(",-123.456e+4567\r\n", reply), 17);
  ASSERT_EQ(reply.back(), "-123.456e4567");
  ASSERT_EQ(ParseBytes(",+123\r\n", reply), 7);
  ASSERT_EQ(reply.back(), "123");
  ASSERT_EQ(ParseBytes(",+12.\r\n", reply), 7);
  ASSERT_EQ(reply.back(), "12");
  ASSERT_EQ(ParseBytes(",+12.e14\r\n", reply), 10);
  ASSERT_EQ(reply.back(), "12e14");
  ASSERT_EQ(ParseBytes(",+123e12\r\n", reply), 10);
  ASSERT_EQ(reply.back(), "123e12");
  ASSERT_EQ(ParseBytes(",-123\r\n", reply), 7);
  ASSERT_EQ(reply.back(), "-123");
  ASSERT_EQ(ParseBytes(",-1234.\r\n", reply), 9);
  ASSERT_EQ(reply.back(), "-1234");
  ASSERT_EQ(ParseBytes(",-123.e12\r\n", reply), 11);
  ASSERT_EQ(reply.back(), "-123e12");
  ASSERT_EQ(ParseBytes(",123.456e\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",-123.456e\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",123.456e+\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",123.456e-\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",123.2.34\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",123.34e1.23\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",123.2abc34\r\n", reply), -1);
  ASSERT_EQ(ParseBytes(",e123.34\r\n", reply), -1);
}
}  // namespace erukv::cli::resp_parser
