#ifndef ERUKV_CONNECTION_CONNECTION_CALLBACK_H_
#define ERUKV_CONNECTION_CONNECTION_CALLBACK_H_

#include <functional>

namespace erukv::connection {
class Connection;

using ConnectionCallback = std::function<void(Connection*)>;
}  // namespace erukv::connection

#endif  // ERUKV_CONNECTION_CONNECTION_CALLBACK_H_
