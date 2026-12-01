"""Ordered composition, pure arithmetic and all-or-nothing target validation."""
from copy import deepcopy
from decimal import Decimal
import logging
from test.test_strategy_contract import (
    HostileName, IndependentSource, IndependentStrategy, UnreadableDict, contract_case,
    pure_plan_target,
)
from types import MethodType
from unittest.mock import Mock, call, create_autospec, patch

import pytest

from autorepeater import reporting, strategies, strategy_contract
from autorepeater.composite_config import CompositeComponent, CompositeConfig
from autorepeater.composite_strategy import (
    CompositeSnapshot, CompositeStrategy, PreparedCompositeComponent, PreparedCompositeSource,
    prepare_composite_source,
)
from autorepeater.diagnostic_facts import AccountSourceHeader, AmbiguousOwnership, consume_steps
from autorepeater.logging_config import LOGGER_NAME
from autorepeater.portfolio import TargetPortfolio, validate_target
from autorepeater.strategy_contract import (
    AlgorithmDefinition, PreparationContext, PreparedStrategy, Strategy, create_strategy,
    iter_strategy_plan, iter_strategy_snapshot,
)
from autorepeater.strategy_data import (
    DataAccessError, InstrumentType, PortfolioEntry, PositionEvent, StrategyData,
)
from autorepeater.strategy_plan import (AllocationProfile, StrategyContext, StrategyDecision,
                                        StrategyPlan, TradeMode)


def make_composite(children, weights=None, name='root', algorithms=None, sources=None):
    """Create a composition from saved factories without a registry or config I/O."""
    weights = weights or ['0.25'] * len(children)
    algorithms = algorithms or ['LEAF'] * len(children)
    sources = sources or [str(index) for index in range(len(children))]
    prepared = PreparedCompositeSource(name, tuple(
        PreparedCompositeComponent(algorithm, src, Decimal(weight),
                                   PreparedStrategy(lambda value: value, child, src))
        for child, weight, algorithm, src in zip(children, weights, algorithms, sources)),
            component_drift_limit=Decimal('0.20'))
    return CompositeStrategy(prepared)


def mock_child(target=None):
    """Strict contract mock with an opaque snapshot and a complete target."""
    child = create_autospec(Strategy, instance=True, spec_set=True)
    child.load_snapshot.side_effect = lambda data: object()
    target = target if target is not None else TargetPortfolio(
        {'uid': Decimal('1')}, {'uid': Decimal('2')})
    child.allocation_profile.return_value = AllocationProfile(
        {'uid': Decimal(1)}, {'uid': Decimal(2)}, Decimal(0))
    child.build_plan.side_effect = lambda _snapshot, context: StrategyPlan(
        context.path, context.budget, target, Decimal(0),
        StrategyDecision(TradeMode.BUY_ONLY, False, 'test leaf', None, None),
        (), {}, context.positions)
    child.event_accounts.return_value = ('dst',)
    child.should_rebalance.return_value = False
    return child


@pytest.fixture(name='shared_plan_case')
def fixture_shared_plan_case():
    """Two virtual owners over one shared destination position."""
    strategy = make_composite([mock_child(), mock_child()], ['.6', '.4'])
    snapshot = CompositeSnapshot((object(), object()))
    position = PortfolioEntry('uid', InstrumentType.SHARE, 'RUB', Decimal(2), Decimal(10), '')
    context = StrategyContext((), Decimal(100), Decimal(20), False, (position,),
                              {'uid': Decimal(2)})
    return strategy, snapshot, context


@pytest.mark.parametrize('error_type', [RuntimeError, StopIteration])
def test_nested_plan_emits_shared_uid_before_late_child_fails(shared_plan_case, error_type, caplog):
    """Root and inner warnings arrive in order before the custom child fails once."""
    branch, child_snapshot, context = shared_plan_case
    late, unreached = mock_child(), mock_child()
    root = make_composite([branch, late, unreached], ['.5', '.25', '.25'])
    snapshot = CompositeSnapshot((child_snapshot, object(), object()))
    original = error_type('late child error')
    args = [
        ('uid', (((0,), Decimal('.5'), Decimal(5)),
                 ((1,), Decimal('.25'), Decimal('2.5')), ((2,), Decimal('.25'), Decimal('2.5')))),
        ('uid', (((0, 0), Decimal('.6'), Decimal(3)), ((0, 1), Decimal('.4'), Decimal(2)))),
    ]

    def fail(current_snapshot, inputs):
        assert current_snapshot is snapshot.children[1]
        assert inputs.path == (1,)
        assert [record.args for record in caplog.records] == args
        assert [record.levelno for record in caplog.records] == [logging.WARNING] * 2
        for child in branch.children:
            child.build_plan.assert_called_once()
        logging.getLogger(LOGGER_NAME).warning('custom child plan')
        raise original

    late.build_plan.side_effect = fail
    with pytest.raises(error_type) as error:
        consume_steps(iter_strategy_plan(root, snapshot, context), reporting.emit_diagnostic)
    assert error.value is original
    assert caplog.messages[-1] == 'custom child plan'
    assert len(caplog.records) == 3
    late.build_plan.assert_called_once()
    unreached.build_plan.assert_not_called()


@pytest.mark.parametrize('dictionary', [UnreadableDict(), vars(IndependentStrategy)['__dict__']])
def test_inherited_plan_pair_ignores_internal_instance_names_and_dict(shared_plan_case, dictionary):
    """Instance shadows cannot disable inherited planning facts or read its dictionary."""
    strategy, snapshot, context = shared_plan_case
    inherited = type('InheritedComposite', (CompositeStrategy,), {'__dict__': dictionary})
    marked = inherited(strategy.source)
    setattr(marked, HostileName('_plan_step_pair'), None)
    marked._build_plan_steps = None  # pylint: disable=protected-access
    facts = []
    assert consume_steps(iter_strategy_plan(marked, snapshot, context), facts.append) == (
        strategy.build_plan(snapshot, context))
    assert facts == [AmbiguousOwnership('uid', (
        ((0,), Decimal('.6'), Decimal(6)), ((1,), Decimal('.4'), Decimal(4))))]


@pytest.mark.parametrize('replacement', ['class', 'instance', 'other_instance', 'static'])
def test_plan_public_method_replacement_is_invoked_once(shared_plan_case, replacement, monkeypatch):
    """A substituted method owns the call and its result without intrinsic facts."""
    strategy, snapshot, context = shared_plan_case
    result = object()
    build = Mock(return_value=result)

    def replacement_plan(self, child_snapshot, inputs):
        return build(self, child_snapshot, inputs)

    if replacement == 'class':
        monkeypatch.setattr(CompositeStrategy, 'build_plan', replacement_plan)
        expected = (strategy, snapshot, context)
    elif replacement == 'instance':
        monkeypatch.setattr(strategy, 'build_plan', build)
        expected = (snapshot, context)
    elif replacement == 'other_instance':
        other = CompositeStrategy(strategy.source)
        monkeypatch.setattr(strategy, 'build_plan', MethodType(replacement_plan, other))
        expected = (other, snapshot, context)
    else:
        monkeypatch.setattr(CompositeStrategy, 'build_plan', staticmethod(build))
        expected = (snapshot, context)
    facts = []
    assert consume_steps(iter_strategy_plan(strategy, snapshot, context), facts.append) is result
    build.assert_called_once_with(*expected)
    assert not facts
    for child in strategy.children:
        child.build_plan.assert_not_called()


@pytest.mark.parametrize('invalid_pair', ['tuple', 'copied', 'hostile_name'])
def test_first_plan_marker_must_belong_to_its_defining_class(shared_plan_case, invalid_pair):
    """An unverified marker leaves the inherited method on its ordinary route."""
    strategy, snapshot, context = shared_plan_case
    original = vars(CompositeStrategy)['_plan_step_pair']
    namespace = {}
    if invalid_pair == 'tuple':
        namespace['_plan_step_pair'] = (original.owner, original.plain, original.steps)
    elif invalid_pair == 'copied':
        namespace['_plan_step_pair'] = original
    marked = type('MarkedComposite', (CompositeStrategy,), namespace)
    if invalid_pair == 'hostile_name':
        setattr(marked, HostileName('_plan_step_pair'), None)
    facts = []
    assert consume_steps(iter_strategy_plan(marked(strategy.source), snapshot, context),
                         facts.append) == strategy.build_plan(snapshot, context)
    assert not facts


def test_plan_adapter_resolves_custom_getattribute_for_public_method_once(shared_plan_case):
    """A custom descriptor participates only when Python resolves the public method."""
    strategy, snapshot, context = shared_plan_case
    accesses = Mock()
    result = object()
    build = Mock(return_value=result)

    class PublicAccess:  # pylint: disable=too-few-public-methods
        """Record each lookup routed through this descriptor."""

        def __get__(self, instance, owner):
            accesses(instance)
            return lambda name: object.__getattribute__(instance, name)

    custom = type('CustomAccess', (CompositeStrategy,), {
        '__getattribute__': PublicAccess(), 'build_plan': staticmethod(build),
    })(strategy.source)
    accesses.reset_mock()
    facts = []
    assert consume_steps(iter_strategy_plan(custom, snapshot, context), facts.append) is result
    accesses.assert_called_once_with(custom)
    build.assert_called_once_with(snapshot, context)
    assert not facts


def test_plan_adapter_retains_override_and_metaclass_fallback(shared_plan_case, caplog):
    """Public overrides can call super and keep their own diagnostics."""
    strategy, snapshot, context = shared_plan_case

    class OverrideComposite(CompositeStrategy):
        """A user implementation can extend the ordinary plan contract."""

        def build_plan(self, snapshot, context):
            logging.getLogger(LOGGER_NAME).warning('custom build')
            return super().build_plan(snapshot, context)

    class CustomMeta(type):
        """Ordinary lookup is required for a nonstandard metaclass."""

    custom_meta = CustomMeta('CustomComposite', (CompositeStrategy,), {})
    expected = strategy.build_plan(snapshot, context)
    for cls in (OverrideComposite, custom_meta):
        actual = consume_steps(iter_strategy_plan(cls(strategy.source), snapshot, context),
                               reporting.emit_diagnostic)
        assert actual == expected
    assert caplog.messages == ['custom build']


def test_plan_adapter_falls_back_if_class_namespace_changes(shared_plan_case, monkeypatch):
    """A partial class namespace read cannot select the built-in pair."""
    strategy, snapshot, context = shared_plan_case

    class ChangedNamespace:  # pylint: disable=too-few-public-methods
        """Interrupt class namespace iteration like a concurrent edit."""

        @staticmethod
        def items():
            """Raise after the first namespace entry."""
            yield 'entry', None
            raise RuntimeError('dictionary changed size during iteration')

    monkeypatch.setattr(strategy_contract, 'vars', lambda _cls: ChangedNamespace(), raising=False)
    facts = []
    assert consume_steps(iter_strategy_plan(strategy, snapshot, context), facts.append) == (
        strategy.build_plan(snapshot, context))
    assert not facts


def test_plan_adapter_leaves_public_name_collisions_to_python(shared_plan_case):
    """A public lookup error propagates before any child is called."""
    strategy, snapshot, context = shared_plan_case

    class PublicCollision(HostileName):
        """Collide with the requested public method."""

        def __hash__(self):
            return hash('build_plan')

    setattr(strategy, PublicCollision('other'), None)
    with pytest.raises(AssertionError, match='unexpected name comparison'):
        consume_steps(iter_strategy_plan(strategy, snapshot, context))
    for child in strategy.children:
        child.build_plan.assert_not_called()


def test_plan_adapter_leaves_sparse_namespace_keys_untouched(shared_plan_case):
    """Inspect raw entries without hashing or comparing unusual class keys."""
    strategy, snapshot, context = shared_plan_case

    class CollidingName(str):
        """Allow a collision at class creation, then reject comparison."""

        fail_on_comparison = False

        def __hash__(self):
            return hash('other class attribute')

        def __eq__(self, other):
            if self.fail_on_comparison:
                raise AssertionError('raw class keys were compared')
            return str.__eq__(self, other)

    assert hash(CollidingName('a')) != hash('build_plan')
    subclass = type('SparseComposite', (CompositeStrategy,),
                    {CollidingName('a'): 1, CollidingName('b'): 2})
    for index in range(200):
        setattr(subclass, f'temporary_{index}', None)
    for index in range(200):
        delattr(subclass, f'temporary_{index}')
    strategy = subclass(strategy.source)
    CollidingName.fail_on_comparison = True
    facts = []
    assert consume_steps(iter_strategy_plan(strategy, snapshot, context), facts.append) == (
        strategy.build_plan(snapshot, context))
    assert not facts


@pytest.mark.parametrize('error_type', [DataAccessError, StopIteration])
def test_composite_emits_prior_snapshot_facts_when_custom_child_fails(error_type, caplog):
    """A late custom failure preserves earlier messages and stops remaining children."""
    account, data = contract_case('ACCOUNT')
    custom = mock_child()
    unreached = mock_child()
    strategy = make_composite([make_composite([account]), custom, unreached])
    original = error_type('late child error')

    def fail(port):
        assert port is data
        assert caplog.messages == ['src account', 'uid - 6.0 - RUB - 12.0',
                                   'RUB - 100.0', 'total: 12.000000000']
        logging.getLogger(LOGGER_NAME).info('custom child load')
        raise original

    custom.load_snapshot.side_effect = fail
    expected_type = RuntimeError if error_type is StopIteration else error_type
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        with pytest.raises(expected_type) as error:
            consume_steps(iter_strategy_snapshot(strategy, data), reporting.emit_diagnostic)
    if error_type is StopIteration:
        assert str(error.value) == 'generator raised StopIteration'
        assert error.value.__cause__ is original
        assert error.value.__context__ is original
    else:
        assert error.value is original
    assert caplog.messages[-1] == 'custom child load'
    assert caplog.messages.count('custom child load') == 1
    assert data.mock_calls == [call.get_portfolio('00123')]
    custom.load_snapshot.assert_called_once_with(data)
    unreached.load_snapshot.assert_not_called()


@pytest.mark.parametrize('with_diagnostics', [False, True])
def test_composite_child_port_preserves_snapshot_generator_boundary(with_diagnostics):
    """An inner port failure keeps its original cause through nested compositions."""
    account, data = contract_case('ACCOUNT')
    unreached = mock_child()
    strategy = make_composite([make_composite([account]), unreached])
    original = StopIteration('child port failed')
    prior = LookupError('port lookup failed')

    def fail(_account):
        raise original from prior

    data.get_portfolio.side_effect = fail
    facts = []
    with pytest.raises(RuntimeError, match='generator raised StopIteration') as error:
        if with_diagnostics:
            consume_steps(iter_strategy_snapshot(strategy, data), facts.append)
        else:
            strategy.load_snapshot(data)
    assert error.value.__cause__ is original
    assert error.value.__context__ is original
    assert original.__cause__ is prior
    assert original.__context__ is None
    assert facts == ([AccountSourceHeader()] if with_diagnostics else [])
    assert data.mock_calls == [call.get_portfolio('00123')]
    unreached.load_snapshot.assert_not_called()


def test_preparer_uses_context_in_order_and_keeps_saved_factories():
    """The source name and each factory are frozen before any constructor runs."""
    children = [mock_child(), mock_child(), mock_child()]
    config = CompositeConfig('chosen', (
        CompositeComponent('LEAF', 'repeat', Decimal('0.4')),
        CompositeComponent('LEAF', 'repeat', Decimal('0.3')),
        CompositeComponent('OTHER', 'opaque source', Decimal('0.1'))),
            component_drift_limit=Decimal('0.20'))
    factories = [Mock(return_value=child) for child in children]
    prepared_children = [PreparedStrategy(factory, object(), component.src)
                         for factory, component in zip(factories, config.components)]
    context = create_autospec(PreparationContext, instance=True, spec_set=True)
    context.prepare.side_effect = prepared_children
    with patch('autorepeater.composite_strategy.select_composite_config',
               autospec=True, spec_set=True, return_value=config) as select:
        prepared = prepare_composite_source('chosen', context)
        select.assert_called_once_with('chosen', warn=None)
        assert context.prepare.call_args_list == [
            call(item.algoritm, item.src) for item in config.components]
        assert [item.prepared for item in prepared.components] == prepared_children
        for factory in factories:
            factory.assert_not_called()
    with patch('builtins.open', side_effect=AssertionError('constructor I/O')), \
            patch('pathlib.Path.open', side_effect=AssertionError('constructor I/O')):
        strategy = create_strategy(PreparedStrategy(CompositeStrategy, prepared, 'chosen'))
    assert strategy.children == tuple(children)
    for factory, child_prepared in zip(factories, prepared_children):
        factory.assert_called_once_with(child_prepared.prepared_source)


def test_real_preparation_tree_repeats_siblings_without_rereading_at_creation(monkeypatch):
    """Actual COMPOSITE preparation uses cycle tracking and creates distinct occurrences."""
    monkeypatch.setattr(strategies, 'ALGORITHMS', {})
    strategies.register_algorithm('COMPOSITE', AlgorithmDefinition(
        prepare_composite_source, CompositeStrategy))
    strategies.register_algorithm('LEAF', AlgorithmDefinition(
        IndependentStrategy.prepare_source, IndependentStrategy))
    catalog = {
        'root': CompositeConfig('root', (
            CompositeComponent('COMPOSITE', 'branch', Decimal('0.5')),
            CompositeComponent('COMPOSITE', 'branch', Decimal('0.5'))),
                component_drift_limit=Decimal('0.20')),
        'branch': CompositeConfig('branch', (
            CompositeComponent('LEAF', 'quote:uid', Decimal('1')),),
                component_drift_limit=Decimal('0.20')),
    }
    with patch('autorepeater.composite_strategy.select_composite_config',
               autospec=True, spec_set=True,
               side_effect=lambda name, **_options: catalog[name]) as select:
        prepared = strategies.prepare_strategy('COMPOSITE', 'root')
        assert select.call_args_list == [call('root', warn=None), call('branch', warn=None),
                                         call('branch', warn=None)]
    monkeypatch.setattr(strategies, 'ALGORITHMS', {})
    catalog.clear()
    with patch('builtins.open', side_effect=AssertionError('creation I/O')), \
            patch('pathlib.Path.open', side_effect=AssertionError('creation I/O')):
        strategy = create_strategy(prepared)
    first, second = strategy.children
    assert first is not second
    assert first.children[0] is not second.children[0]
    assert first.children[0].source == second.children[0].source == IndependentSource('uid')


def test_composite_preparation_errors_propagate_before_factories():
    """A failed child leaves every preceding saved factory uncalled."""
    config = CompositeConfig('root', (
        CompositeComponent('LEAF', 'ok', Decimal('0.5')),
        CompositeComponent('LEAF', 'bad', Decimal('0.5'))), component_drift_limit=Decimal('0.20'))
    factory = Mock()
    context = create_autospec(PreparationContext, instance=True, spec_set=True)
    error = ValueError('bad child source')
    context.prepare.side_effect = [PreparedStrategy(factory, None, 'ok'), error]
    with patch('autorepeater.composite_strategy.select_composite_config', return_value=config):
        with pytest.raises(ValueError) as caught:
            prepare_composite_source('root', context)
    assert caught.value is error
    assert context.prepare.call_args_list == [call('LEAF', 'ok'), call('LEAF', 'bad')]
    factory.assert_not_called()


def test_snapshots_are_fresh_ordered_and_opaque():
    """The composite passes each child's snapshot back without inspecting it."""
    children = [mock_child(), mock_child()]
    strategy = make_composite(children, ['0.4', '0.2'])
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    timeline = Mock()
    for index, child in enumerate(children):
        timeline.attach_mock(child, f'child{index}')
    first, second = strategy.load_snapshot(data), strategy.load_snapshot(data)
    assert first is not second
    assert first.children[0] is not second.children[0]
    assert timeline.mock_calls == [
        call.child0.load_snapshot(data), call.child1.load_snapshot(data)] * 2
    timeline.reset_mock()
    with patch('builtins.open', side_effect=AssertionError('build I/O')), \
            patch('pathlib.Path.open', side_effect=AssertionError('build I/O')):
        pure_plan_target(strategy, first, Decimal('100'))
    calls = [item for item in timeline.mock_calls if item[0].endswith('build_plan')]
    assert [item.args[0] for item in calls] == list(first.children)
    assert [item.args[1].budget for item in calls] == [Decimal(40), Decimal(20)]
    assert data.mock_calls == []


def test_nested_allocations_and_leaf_reserves_leave_unallocated_cash():
    """Each level multiplies full budgets; reserves are applied once by actual leaves."""
    account, data = contract_case('ACCOUNT')
    index, _ = contract_case('INDEX')
    branch = make_composite([account, index], ['0.4', '0.2'], name='branch')
    leaf = IndependentStrategy(IndependentSource('uid'))
    root = make_composite([branch, leaf], ['0.5', '0.25'], algorithms=['COMPOSITE', 'LEAF'])
    snapshot = root.load_snapshot(data)
    data.reset_mock()
    with patch.object(account, 'build_target', wraps=account.build_target) as account_build, \
            patch.object(index, 'build_target', wraps=index.build_target) as index_build, \
            patch.object(leaf, 'build_target', wraps=leaf.build_target) as leaf_build:
        target = pure_plan_target(root, snapshot, Decimal('100'))
    account_build.assert_called_once_with(snapshot.children[0].children[0], Decimal('20'))
    index_build.assert_called_once_with(snapshot.children[0].children[1], Decimal('10'))
    leaf_build.assert_called_once_with(snapshot.children[1], Decimal('25'))
    assert target == TargetPortfolio({'uid': Decimal('25.15')}, {'uid': Decimal('2')})
    assert target.quantities['uid'] * target.prices['uid'] == Decimal('50.30')
    assert data.mock_calls == []


def test_uid_sums_fractional_zero_and_prices_only_from_contributors():
    """Keep independent contributions and ignore spare estimates in financial plans."""
    targets = [
        TargetPortfolio({'uid': Decimal('1.25'), 'zero': Decimal(0)},
                        {'uid': Decimal(2), 'zero': Decimal(0), 'unused': Decimal(999)}),
        TargetPortfolio({'uid': Decimal('.5')}, {'uid': Decimal(3), 'zero': Decimal(999)}),
    ]
    originals = deepcopy(targets)
    strategy = make_composite([mock_child(target) for target in targets])
    snapshot = strategy.load_snapshot(create_autospec(StrategyData, instance=True, spec_set=True))
    result = pure_plan_target(strategy, snapshot, Decimal(100))
    assert result == TargetPortfolio({'uid': Decimal('1.75'), 'zero': Decimal(0)},
                                     {'uid': Decimal(3), 'zero': Decimal(0)})
    validate_target(result)
    result.quantities['uid'] = Decimal(99)
    assert targets == originals


@pytest.mark.parametrize('budget', [None, True, 1, 1.0, '1', Decimal('NaN'), Decimal('sNaN'),
                                    Decimal('Infinity'), Decimal('-Infinity'),
                                    Decimal('0'), Decimal('-1')])
def test_invalid_composite_budget_never_calls_child_build(budget):
    """Reject invalid full budgets before allocating anything to children."""
    child = mock_child()
    strategy = make_composite([child])
    snapshot = strategy.load_snapshot(create_autospec(StrategyData, instance=True, spec_set=True))
    with pytest.raises(ValueError, match='budget'):
        strategy.build_plan(
            snapshot, StrategyContext((), budget, Decimal(0), False, (), {'uid': Decimal(2)}))
    child.build_plan.assert_not_called()


@pytest.mark.parametrize('empty_index', [0, 1, 2])
@pytest.mark.parametrize('nested', [False, True])
def test_empty_child_skips_whole_target_after_building_every_child(empty_index, nested):
    """Empty leaves at any level abort composition with their full source path."""
    children = [mock_child() for _ in range(3)]
    original = children[empty_index].build_plan.side_effect
    children[empty_index].build_plan.side_effect = lambda snapshot, context: __import__(
        'dataclasses').replace(original(snapshot, context), target=TargetPortfolio({}, {}))
    strategy = make_composite(children, name='branch')
    expected = f'COMPOSITE/branch -> LEAF/{empty_index}: empty target'
    if nested:
        sibling = mock_child()
        strategy = make_composite([sibling, strategy], ['0.5', '0.5'],
                                  algorithms=['LEAF', 'COMPOSITE'], sources=['ok', 'branch'])
        expected = 'COMPOSITE/root -> ' + expected
    snapshot = strategy.load_snapshot(create_autospec(StrategyData, instance=True, spec_set=True))
    with pytest.raises(ValueError, match='positive quantity'):
        pure_plan_target(strategy, snapshot, Decimal('100'))
    assert children[empty_index].build_plan.called


@pytest.mark.parametrize('bad_target, message', [
    (TargetPortfolio({'bad': Decimal('1')}, {}), 'price for UID: bad'),
    (TargetPortfolio({'bad': Decimal('NaN')}, {'bad': Decimal('1')}), 'quantity for UID: bad'),
    (TargetPortfolio({'bad': Decimal('1')}, {'bad': Decimal('Infinity')}), 'price for UID: bad'),
    (TargetPortfolio({}, []), 'prices'),
])
def test_late_invalid_target_is_not_hidden_by_early_empty(bad_target, message):
    """All child target validation precedes the empty-target decision."""
    early = mock_child()
    late = mock_child(bad_target)
    strategy = make_composite([early, late])
    snapshot = strategy.load_snapshot(create_autospec(StrategyData, instance=True, spec_set=True))
    with pytest.raises(ValueError, match=message):
        pure_plan_target(strategy, snapshot, Decimal('100'))
    assert early.build_plan.call_count == late.build_plan.call_count == 1


@pytest.mark.parametrize('phase', ['load_snapshot', 'build_plan'])
@pytest.mark.parametrize('error', [DataAccessError('read failed'), ValueError('bad data'),
                                   RuntimeError('programming error')])
def test_child_errors_propagate_without_empty_fallback(phase, error):
    """Transport, data and programming failures retain identity and cause."""
    early, late = mock_child(), mock_child()
    strategy = make_composite([early, late])
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    snapshot = strategy.load_snapshot(data)
    getattr(late, phase).side_effect = error
    with pytest.raises(type(error)) as caught:
        if phase == 'load_snapshot':
            strategy.load_snapshot(data)
        else:
            pure_plan_target(strategy, snapshot, Decimal('100'))
    assert caught.value is error
    assert data.mock_calls == []


def test_event_accounts_union_order_and_all_child_decisions():
    """Nested children share one ordered subscription; an early True never short circuits."""
    children = [mock_child() for _ in range(3)]
    declarations = [('src1', 'dst'), ('src2', 'dst'), ('src1', 'src3', 'dst')]
    for child, accounts in zip(children, declarations):
        child.event_accounts.return_value = accounts
    children[0].should_rebalance.return_value = True
    branch = make_composite(children[:2], name='branch')
    strategy = make_composite([branch, children[2]])
    event = PositionEvent(False, '', (), (), 'ping')
    with patch('builtins.open', side_effect=AssertionError('event I/O')):
        assert strategy.event_accounts('dst') == ('src1', 'dst', 'src2', 'src3')
        assert strategy.should_rebalance(event, 'dst') is True
    for child in children:
        child.event_accounts.assert_called_once_with('dst')
        child.should_rebalance.assert_called_once_with(event, 'dst')


@pytest.mark.parametrize('accounts', [None, [], ['dst'], (), ('',), ('bad id',),
                                      (1,), (True,), ('dst', 'dst'), ('dst', [])])
def test_invalid_child_accounts_are_checked_before_union(accounts):
    """Duplicates, bad types and empty children cannot disappear through flattening."""
    early, late = mock_child(), mock_child()
    late.event_accounts.return_value = accounts
    strategy = make_composite([early, late])
    with pytest.raises(ValueError, match='event_accounts'):
        strategy.event_accounts('dst')
    early.event_accounts.assert_called_once_with('dst')
    late.event_accounts.assert_called_once_with('dst')


@pytest.mark.parametrize('decision', [None, 0, 1, 'true', [], Decimal('1')])
def test_late_nonbool_decision_is_not_hidden_by_early_true(decision):
    """Validate each child's strict bool even after another child requests a rebalance."""
    children = [mock_child() for _ in range(3)]
    children[0].should_rebalance.return_value = True
    children[1].should_rebalance.return_value = decision
    strategy = make_composite(children)
    event = PositionEvent(False, '', (), (), 'ping')
    with pytest.raises(ValueError, match='should_rebalance.*bool'):
        strategy.should_rebalance(event, 'dst')
    for child in children:
        child.should_rebalance.assert_called_once_with(event, 'dst')
