"""Finite SDK sync unary deadlines; stream lifetimes remain unrestricted."""
from collections import namedtuple
from math import isfinite

import grpc

from autorepeater.read_budget import remaining_read_timeout
from autorepeater.submission_guard import check_submission_guard
from autorepeater.tinvest_portfolio_presence import record_portfolio_presence


class _CallDetails(namedtuple('_CallDetails', (
        'method', 'timeout', 'metadata', 'credentials', 'wait_for_ready', 'compression')),
                   grpc.ClientCallDetails):
    """Copy all grpc.ClientCallDetails attributes while replacing timeout."""


class UnaryDeadlineInterceptor(grpc.UnaryUnaryClientInterceptor):  # pylint: disable=too-few-public-methods
    """Bound the first unary attempt without retries or stream interception."""

    def __init__(self, timeout=10):
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not isfinite(timeout) or timeout <= 0):
            raise ValueError('unary timeout must be positive and finite')
        self.timeout = timeout

    def intercept_unary_unary(self, continuation, client_call_details, request):
        if client_call_details.method.endswith(('/PostOrder', '/PostSandboxOrder')):
            check_submission_guard()
        timeout = client_call_details.timeout
        timeout = self.timeout if timeout is None else min(timeout, self.timeout)
        remaining = remaining_read_timeout()
        if remaining is not None:
            timeout = min(timeout, remaining)
        details = _CallDetails(
            client_call_details.method, timeout,
            client_call_details.metadata, client_call_details.credentials,
            client_call_details.wait_for_ready, client_call_details.compression)
        call = continuation(details, request)
        record_portfolio_presence(details.method, call)
        return call
