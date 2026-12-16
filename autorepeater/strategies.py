"""Explicit algorithm registration and one-launch source preparation."""
from collections.abc import Callable

from autorepeater.account_strategy import (
    ACCOUNT_DIAGNOSTICS, AccountStrategy, prepare_account_source,
)
from autorepeater.composite_strategy import (
    COMPOSITE_DIAGNOSTICS, CompositeStrategy, prepare_composite_source,
)
from autorepeater.index_strategy import INDEX_DIAGNOSTICS, IndexStrategy, prepare_index_source
from autorepeater.neo_strategy import NeoStrategy, prepare_neo_source
from autorepeater.strategy_contract import AlgorithmDefinition, PreparedStrategy
from autorepeater.strategy_contract import UnsupportedSourceError
from autorepeater.strategy_contract import create_strategy as create_prepared_strategy


ALGORITHMS = {}
create_strategy = create_prepared_strategy


def register_algorithm(name, definition):
    """Register an exact algorithm name without consulting any source catalog."""
    if not isinstance(name, str) or not name or any(char.isspace() for char in name):
        raise ValueError('algoritm name must be nonempty and without whitespace')
    if name in ALGORITHMS:
        raise ValueError(f'duplicate algoritm registration: {name}')
    if (not isinstance(definition, AlgorithmDefinition)
            or not callable(definition.prepare_source) or not callable(definition.create)):
        raise TypeError('algorithm definition requires callable prepare_source and create')
    ALGORITHMS[name] = definition


class _PreparationContext:  # pylint: disable=too-few-public-methods
    """Track active source pairs for one launch; completed siblings can be reused."""

    def __init__(self, warn: Callable[[str], None] | None):
        self.path = []
        self.warn = warn

    def prepare(self, algoritm, src):
        """Save one definition's prepared data, rejecting cycles in the active path."""
        if not isinstance(algoritm, str) or not algoritm or algoritm.isspace():
            raise ValueError('algoritm is required')
        if algoritm not in ALGORITHMS:
            raise ValueError(f'unsupported algoritm: {algoritm}')
        if src is None or (isinstance(src, str) and not src.strip()):
            raise UnsupportedSourceError('src is required')
        pair = (algoritm, src)
        if pair in self.path:
            chain = ' -> '.join(f'{algorithm}/{source}' for algorithm, source in self.path + [pair])
            raise ValueError(f'strategy preparation cycle: {chain}')
        definition = ALGORITHMS[algoritm]
        self.path.append(pair)
        try:
            return PreparedStrategy(
                definition.create, definition.prepare_source(src, self), str(src),
                diagnostics=definition.diagnostics)
        finally:
            self.path.pop()


def prepare_strategy(algoritm, src, *, warn: Callable[[str], None] | None = None):
    """Prepare a fresh launch tree without constructing strategies or an SDK client."""
    return _PreparationContext(warn).prepare(algoritm, src)


register_algorithm('ACCOUNT', AlgorithmDefinition(
    prepare_account_source, AccountStrategy, diagnostics=ACCOUNT_DIAGNOSTICS))
register_algorithm('INDEX', AlgorithmDefinition(
    prepare_index_source, IndexStrategy, diagnostics=INDEX_DIAGNOSTICS))
register_algorithm('COMPOSITE', AlgorithmDefinition(
    prepare_composite_source, CompositeStrategy, diagnostics=COMPOSITE_DIAGNOSTICS))
register_algorithm('NEO', AlgorithmDefinition(prepare_neo_source, NeoStrategy))
