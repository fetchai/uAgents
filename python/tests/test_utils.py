import logging

from uagents.utils import get_logger


def test_get_logger_does_not_add_duplicate_handlers():
    name = "uagents-test-duplicate-handlers"
    logger = get_logger(name)
    handlers_after_first_call = len(logger.handlers)

    logger = get_logger(name)
    logger = get_logger(name, level=logging.DEBUG)

    assert len(logger.handlers) == handlers_after_first_call
    assert logger.level == logging.DEBUG
