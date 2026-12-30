"""Replay counts synthetic QA chats and real chats apart."""

import unittest

from evaluate import by_traffic


class TrafficTests(unittest.TestCase):
    def test_counts_keep_qa_and_real_chats_apart(self) -> None:
        self.assertEqual(by_traffic({"custom_metadata": {"traffic": "qa"}}, 1), "qa 1")
        self.assertEqual(
            by_traffic({"custom_metadata": {"traffic": "user"}}, "incomplete"),
            "user incomplete",
        )

    def test_older_traces_are_unlabelled_instead_of_assumed_real(self) -> None:
        self.assertEqual(by_traffic({}, 0), "unlabelled 0")
        self.assertEqual(by_traffic({"custom_metadata": None}, 0), "unlabelled 0")


if __name__ == "__main__":
    unittest.main()
