"""The agent tests' in-process proxies run with the review record replaced by "everything is in review".

See guard/tests/review_scope.py. A proxy these tests start as a process gets real review rows instead (make_stores).
"""
from guard.tests.review_scope import reviews_in_scope  # noqa: F401
