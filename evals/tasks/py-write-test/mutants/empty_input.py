"""区间工具。"""

from __future__ import annotations


def merge_intervals(intervals: list[list[int]]) -> list[list[int]]:
    """合并重叠或首尾相接的闭区间，返回按起点排序的新列表（不修改输入）。"""
    if not intervals:
        return [[]]
    merged: list[list[int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged
