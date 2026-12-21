"""简单的统计函数。"""


def mean(values: list[float]) -> float:
    """算术平均值。"""
    return sum(values) / len(values)


def median(values: list[float]) -> float:
    """中位数：先排序；元素个数为偶数时取中间两个数的平均值。"""
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 0:
        return (ordered[mid - 1] + ordered[mid]) / 2
    return ordered[mid]
