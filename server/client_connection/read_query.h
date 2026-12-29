#ifndef ERUKV_SERVER_CLIENT_CONNECTION_READ_QUERY_H_
#define ERUKV_SERVER_CLIENT_CONNECTION_READ_QUERY_H_

#include <sys/types.h>

#include "connection/connection_callback.h"

namespace erukv {
class Client;
class Server;
}  // namespace erukv

namespace erukv::client_connection {
connection::ConnectionCallback CreateReadQueryCallback(Server* server,
                                                       Client* client);
// Sends the replies to the queries `client` ran, once the server has flushed
// the AOF for them, and pauses reading while too much output is unsent.
void ReplyToQueries(Server* server, Client* client);
}  // namespace erukv::client_connection

#endif  // ERUKV_SERVER_CLIENT_CONNECTION_READ_QUERY_H_
