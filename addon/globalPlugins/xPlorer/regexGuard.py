# regexGuard.py

# Screening and time budget for user-supplied regular expressions.

import re
import time

MAX_PATTERN_LENGTH = 200
PREVIEW_BUDGET_SECONDS = 0.25

# A group that already repeats something inside and is itself repeated,
# such as (a+)+ or (a*)* or (a{2,})+, the classic catastrophic-backtracking shape.
_NESTED_REPEAT_RE = re.compile(
	r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d*,\d*\})(?:[^()\\]|\\.)*\)(?:[+*]|\{\d*,\d*\})"
)


def isRiskyPattern(pattern):
	if len(pattern) > MAX_PATTERN_LENGTH:
		return True
	return _NESTED_REPEAT_RE.search(pattern) is not None


class TimeBudget:
	def __init__(self, seconds):
		self._deadline = time.monotonic() + seconds

	def exceeded(self):
		return time.monotonic() > self._deadline
