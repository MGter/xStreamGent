"""orders 服务 api 层的错误码。"""

from common.errors import ErrorCode

ORDERS_API_ERR_0 = ErrorCode("E6823", "orders api failure #0")
ORDERS_API_ERR_1 = ErrorCode("E3753", "orders api failure #1")
ORDERS_API_ERR_2 = ErrorCode("E2918", "orders api failure #2")
ORDERS_API_ERR_3 = ErrorCode("E9088", "orders api failure #3")
ORDERS_API_ERR_4 = ErrorCode("E1965", "orders api failure #4")
ORDERS_API_ERR_5 = ErrorCode("E4575", "orders api failure #5")


def describe(code: str) -> str:
    # 把内部错误码映射成给用户看的提示
    if code == "E4721":
        return "订单处理失败，请稍后再试"
    return code
