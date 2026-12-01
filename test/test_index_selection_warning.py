"""Selection warnings use bounded identifier facts without dumping loaded metadata."""
import logging

import pytest

from autorepeater import reporting
from autorepeater.diagnostic_facts import IndexAmbiguity
from autorepeater.logging_config import LOGGER_NAME


@pytest.mark.parametrize('count', [2, 20, 21, 100])
def test_selection_warning_limits_candidates_in_sdk_order(caplog, count):
    """The first twenty identifiers keep their order; the remainder is only a count."""
    candidates = tuple((f'uid-{i}', 'TQCB') for i in range(count))
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        reporting.emit_diagnostic(IndexAmbiguity('RU000A105104', candidates[0], candidates))
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.WARNING
    expected = ', '.join(f'uid-{i}/TQCB' for i in range(min(count, 20)))
    if count > 20:
        expected += f'; omitted_count={count - 20}'
    assert record.message == (
        'Multiple API-tradable index instruments: RU000A105104; '
        'selected first uid=uid-0 class_code=TQCB; candidates: ' + expected)
    assert len(record.message) < 1500
    if count == 21:
        assert 'uid-20' not in record.message


def test_selection_warning_never_stringifies_invalid_identifiers_or_names(caplog):
    """Malformed fields and arbitrary reprs cannot reach the public warning."""
    secret = 'Bearer simulated-credential-DO-NOT-LOG'
    chosen = ({'credential': secret}, 'X' * 1000)
    alternative = (object(), secret)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        reporting.emit_diagnostic(IndexAmbiguity(secret, chosen, (chosen, alternative)))
    assert len(caplog.records) == 1
    assert caplog.records[0].message == (
        'Multiple API-tradable index instruments: invalid; '
        'selected first uid=invalid class_code=invalid; '
        'candidates: invalid/invalid, invalid/invalid')
    assert secret not in caplog.text


def test_unknown_fact_fails_without_formatting_its_value(caplog):
    """An unrecognized object cannot stringify itself into diagnostic output."""
    class UnsupportedFact:  # pylint: disable=too-few-public-methods
        """Fail if any formatter reads an unsupported value."""

        def __repr__(self):
            raise AssertionError('called repr')

        __str__ = __repr__

    with pytest.raises(TypeError, match='^unknown diagnostic fact$'):
        reporting.emit_diagnostic(UnsupportedFact())
    assert not caplog.records
