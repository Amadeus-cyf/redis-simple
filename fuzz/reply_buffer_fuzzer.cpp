#include <sys/uio.h>

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "containers/reply_buffer.h"
#include "fuzz/fuzz_input.h"

namespace erukv::fuzz {
namespace {
void Verify(containers::ReplyBuffer* buffer, const std::string& model) {
  Require(buffer->PendingBytes() == model.size());
  Require(buffer->Empty() == model.empty());

  std::vector<iovec> blocks;
  buffer->FillBlocks(&blocks);
  std::string actual;
  actual.reserve(model.size());
  for (const auto& block : blocks) {
    Require(block.iov_base != nullptr);
    Require(block.iov_len > 0);
    actual.append(static_cast<const char*>(block.iov_base), block.iov_len);
  }
  Require(actual == model);
}

void BoundPendingBytes(containers::ReplyBuffer* buffer, std::string* model) {
  constexpr size_t kMaxPendingBytes = 32768;
  constexpr size_t kRetainedBytes = 16384;
  if (model->size() <= kMaxPendingBytes) {
    return;
  }
  const size_t consumed = model->size() - kRetainedBytes;
  buffer->Consume(consumed);
  model->erase(0, consumed);
}

// A main buffer or chunk size from the input: 1 to 64 bytes, so replies
// overflow into the list and fill, reuse, and outgrow the spare chunks, or
// the default when the byte's top bit is set.
size_t ReadSize(FuzzInput* input, size_t default_size) {
  const uint8_t byte = input->ReadByte();
  return (byte & 0x80U) != 0 ? default_size : 1 + (byte % 64);
}

void RunOperations(FuzzInput* input) {
  const size_t buffer_size =
      ReadSize(input, containers::ReplyBuffer::kDefaultBufferSize);
  const size_t chunk_size =
      ReadSize(input, containers::ReplyBuffer::kDefaultChunkSize);
  // The largest sizes so far: the main buffer and at most kMaxSpareChunks
  // spare chunks.
  size_t max_buffer_size = buffer_size;
  size_t max_chunk_size = chunk_size;
  containers::ReplyBuffer buffer(buffer_size, chunk_size);
  std::string model;

  for (size_t operation_count = 0; operation_count < 128 && input->HasData();
       ++operation_count) {
    const uint8_t operation = input->ReadByte() % 7;
    std::string value = input->ReadValue(256);
    switch (operation) {
      case 0:
        Require(buffer.Append(value.data(), value.size()) == value.size());
        model.append(value);
        break;
      case 1: {
        const size_t value_size = value.size();
        model.append(value);
        Require(buffer.Append(std::move(value)) == value_size);
        break;
      }
      case 2: {
        const size_t consumed = input->ReadIndex(model.size() + 4097);
        buffer.Consume(consumed);
        model.erase(0, std::min(consumed, model.size()));
        // What the idle sweep does to a client with nothing left to send.
        if (buffer.Empty() && consumed % 2 == 1) {
          buffer.ReleaseBuffer();
          Require(buffer.BufferCapacity() == 0);
        }
        break;
      }
      case 3:
        value = PadToSize(std::move(value), 5000);
        Require(buffer.Append(value.data(), value.size()) == value.size());
        model.append(value);
        break;
      case 4: {
        // An idle sweep visit, which frees the spare chunks unless one was
        // taken since the previous visit. None is left after two in a row.
        const size_t capacity = buffer.BufferCapacity();
        Require(buffer.ReleaseUnusedSpares() ==
                (buffer.BufferCapacity() < capacity));
        if (value.size() % 2 == 1) {
          buffer.ReleaseUnusedSpares();
          Require(buffer.BufferCapacity() <= max_buffer_size);
        }
        break;
      }
      case 5:
        // A frame many clients share, which is never copied.
        if (!value.empty()) {
          model.append(value);
          const size_t value_size = value.size();
          Require(buffer.AppendShared(std::make_shared<const std::string>(
                      std::move(value))) == value_size);
        }
        break;
      case 6: {
        // The first or last subscription of a client, or a sweep's visit to
        // it.
        const size_t new_buffer_size =
            ReadSize(input, containers::ReplyBuffer::kDefaultBufferSize);
        const size_t new_chunk_size =
            ReadSize(input, containers::ReplyBuffer::kDefaultChunkSize);
        if (value.size() % 2 == 1) {
          buffer.ReleaseOutgrownBuffer();
          break;
        }
        buffer.Resize(new_buffer_size, new_chunk_size);
        max_buffer_size = std::max(max_buffer_size, new_buffer_size);
        max_chunk_size = std::max(max_chunk_size, new_chunk_size);
        break;
      }
      default:
        break;
    }
    BoundPendingBytes(&buffer, &model);
    Verify(&buffer, model);
    Require(buffer.BufferCapacity() <=
            max_buffer_size +
                (containers::ReplyBuffer::kMaxSpareChunks * max_chunk_size));
  }
}
}  // namespace
}  // namespace erukv::fuzz

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
  erukv::fuzz::FuzzInput input(data, size);
  erukv::fuzz::RunOperations(&input);
  return 0;
}
