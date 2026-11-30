"""Logging helpers for local and Yandex Cloud runs."""
from functools import cache
import json
import logging
import os
import sys
from threading import Lock

from pythonjsonlogger import jsonlogger

from autorepeater.constants import IMPORTANT

LOGGER_NAME = 'tinkoffBot'


logger = logging.getLogger(LOGGER_NAME)
_yc_logging_lock = Lock()


class YcLoggingFormatter(jsonlogger.JsonFormatter):
    """Format records for Yandex Cloud Functions logs."""

    def add_fields(self, log_record: dict[str, object], record: logging.LogRecord,
                   message_dict: dict[str, object]) -> None:
        super().add_fields(log_record, record, message_dict)
        log_record['logger'] = record.name
        log_record['level'] = record.levelname.replace(
            'IMPORTANT', 'INFO').replace(
                'WARNING', 'WARN').replace('CRITICAL', 'FATAL')

    def jsonify_log_record(self, log_record: dict[str, object]) -> str:
        """Keep JSON and the original diagnostic when a field cannot be encoded."""
        encode = super().jsonify_log_record
        try:
            encoded = encode(log_record)
        except (TypeError, ValueError, RecursionError):
            safe_record = {}
            for key, value in log_record.items():
                try:
                    safe_record.update(json.loads(encode({key: value}), parse_constant=str))
                except (TypeError, ValueError, RecursionError):
                    if isinstance(key, str):
                        safe_record[key] = '<unserializable>'
        else:
            if 'NaN' not in encoded and 'Infinity' not in encoded:
                return encoded
            # JSON has no non-finite numbers. Keep those diagnostics as strings.
            safe_record = json.loads(encoded, parse_constant=str)
        return json.dumps(safe_record, indent=self.json_indent,
                          ensure_ascii=self.json_ensure_ascii, allow_nan=False)


def _application_level() -> int:
    """Use the same explicit application verbosity for CLI and cloud runs."""
    value = os.environ.get('LOG_LEVEL', 'INFO').strip().upper()
    if value not in ('INFO', 'DEBUG'):
        raise ValueError('LOG_LEVEL must be INFO or DEBUG')
    return logging.DEBUG if value == 'DEBUG' else logging.INFO


def configure_local_logging() -> None:
    """Configure default logging for local CLI runs."""
    level = _application_level()
    logging.addLevelName(IMPORTANT, 'IMPORTANT')
    logging.basicConfig(level=IMPORTANT)
    logging.getLogger().setLevel(IMPORTANT)
    logger.setLevel(level)


@cache
def _yc_output() -> tuple[logging.StreamHandler, YcLoggingFormatter]:
    """Create the cloud output objects once under the configuration lock."""
    return logging.StreamHandler(), YcLoggingFormatter('%(message)s %(level)s %(logger)s')


def _propagates_to_root(candidate: logging.Logger, root: logging.Logger) -> bool:
    current: logging.Logger | None = candidate
    while current is not None and current is not root and current.propagate:
        current = current.parent
    return current is root


def configure_yc_logging() -> None:
    """Route the cloud logging hierarchy through one JSON handler on the root."""
    level = _application_level()
    with _yc_logging_lock:
        logging.addLevelName(IMPORTANT, 'IMPORTANT')
        root = logging.getLogger()
        handler, formatter = _yc_output()
        with handler.lock:
            # Rebind without flushing a stream that a previous owner may have closed.
            handler.stream = sys.stderr
            handler.setFormatter(formatter)
            handler.setLevel(logging.NOTSET)
            handler.filters.clear()
        if not root.handlers:
            # Serialize with the default basicConfig() from module-level logging.
            logging.basicConfig(handlers=[handler])
        if len(root.handlers) != 1 or root.handlers[0] is not handler:
            # Swap the route in one step without closing the previous handlers.
            root.handlers = [handler]

        logger.propagate = True
        # A placeholder can make a dotted logger's actual parent a more distant ancestor.
        for candidate in root.manager.loggerDict.copy().values():
            if isinstance(candidate, logging.Logger) and _propagates_to_root(candidate, root):
                for attached in tuple(candidate.handlers):
                    candidate.removeHandler(attached)
        root.setLevel(logging.INFO)
        logger.setLevel(level)
        logger.disabled = False
