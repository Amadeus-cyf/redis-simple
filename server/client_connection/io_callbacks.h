#ifndef ERUKV_SERVER_CLIENT_CONNECTION_IO_CALLBACKS_H_
#define ERUKV_SERVER_CLIENT_CONNECTION_IO_CALLBACKS_H_

#include "connection/connection_callback.h"

namespace erukv {
class Client;
class Server;
}  // namespace erukv

namespace erukv::client_connection {
enum class CallbackType {
  kReadQuery,
  kWriteReply,
};

// `server` and `client` must outlive the connection the callback is set on.
connection::ConnectionCallback CreateCallback(CallbackType type, Server* server,
                                              Client* client);
}  // namespace erukv::client_connection

#endif  // ERUKV_SERVER_CLIENT_CONNECTION_IO_CALLBACKS_H_
