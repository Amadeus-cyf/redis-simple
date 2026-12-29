#include "server/client_connection/io_callbacks.h"

#include "server/client_connection/read_query.h"
#include "server/client_connection/write_reply.h"

namespace erukv::client_connection {
connection::ConnectionCallback CreateCallback(CallbackType type,
                                              Server* const server,
                                              Client* const client) {
  switch (type) {
    case CallbackType::kReadQuery:
      return CreateReadQueryCallback(server, client);
    case CallbackType::kWriteReply:
      return CreateWriteReplyCallback(server, client);
  }
  return nullptr;
}
}  // namespace erukv::client_connection
