"""orders 服务 worker 层的错误码。"""

from common.errors import ErrorCode

ORDERS_WORKER_ERR_0 = ErrorCode("E5709", "orders worker failure #0")
ORDERS_WORKER_ERR_1 = ErrorCode("E3119", "orders worker failure #1")
ORDERS_WORKER_ERR_2 = ErrorCode("E5056", "orders worker failure #2")
ORDERS_WORKER_ERR_3 = ErrorCode("E7519", "orders worker failure #3")
ORDERS_WORKER_ERR_4 = ErrorCode("E7405", "orders worker failure #4")
ORDERS_WORKER_ERR_5 = ErrorCode("E9134", "orders worker failure #5")
ORDERS_WORKER_RETRY_EXHAUSTED = ErrorCode("E4721", "重试次数用尽")
