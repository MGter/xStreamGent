"""billing 服务 api 层的错误码。"""

from common.errors import ErrorCode

BILLING_API_ERR_0 = ErrorCode("E6305", "billing api failure #0")
BILLING_API_ERR_1 = ErrorCode("E3471", "billing api failure #1")
BILLING_API_ERR_2 = ErrorCode("E7468", "billing api failure #2")
BILLING_API_ERR_3 = ErrorCode("E1791", "billing api failure #3")
BILLING_API_ERR_4 = ErrorCode("E2186", "billing api failure #4")
BILLING_API_ERR_5 = ErrorCode("E9779", "billing api failure #5")
BILLING_API_NEAR_MISS = ErrorCode("E4712", "看起来很像但不是")
