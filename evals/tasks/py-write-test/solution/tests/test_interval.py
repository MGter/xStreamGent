import unittest

from interval import merge_intervals


class MergeIntervalsTest(unittest.TestCase):
    def test_overlapping(self) -> None:
        self.assertEqual(merge_intervals([[1, 3], [2, 6], [8, 10]]), [[1, 6], [8, 10]])

    def test_touching(self) -> None:
        self.assertEqual(merge_intervals([[1, 2], [2, 3]]), [[1, 3]])

    def test_unsorted(self) -> None:
        self.assertEqual(merge_intervals([[8, 10], [1, 3], [2, 4]]), [[1, 4], [8, 10]])

    def test_contained(self) -> None:
        self.assertEqual(merge_intervals([[1, 10], [2, 3]]), [[1, 10]])

    def test_empty(self) -> None:
        self.assertEqual(merge_intervals([]), [])


if __name__ == "__main__":
    unittest.main()
