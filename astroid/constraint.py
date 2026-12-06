# Licensed under the LGPL: https://www.gnu.org/licenses/old-licenses/lgpl-2.1.en.html
# For details: https://github.com/pylint-dev/astroid/blob/main/LICENSE
# Copyright (c) https://github.com/pylint-dev/astroid/blob/main/CONTRIBUTORS.txt

"""Classes representing different types of constraints on inference values."""

from __future__ import annotations

import copy
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Self

from astroid import bases, helpers, nodes, util
from astroid.const import Context
from astroid.context import InferenceContext
from astroid.exceptions import (
    AstroidError,
    AstroidTypeError,
    InferenceError,
    MroError,
)
from astroid.typing import InferenceResult

_NameNodes = nodes.AssignAttr | nodes.Attribute | nodes.AssignName | nodes.Name


class Constraint(ABC):
    """Represents a single constraint on a variable."""

    def __init__(self, node: nodes.NodeNG, negate: bool) -> None:
        self.node = node
        """The node that this constraint applies to."""
        self.negate = negate
        """True if this constraint is negated. E.g., "is not" instead of "is"."""

    @classmethod
    @abstractmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node matched from expr, if expr matches
        the constraint pattern.

        If negate is True, negate the constraint.
        """

    @abstractmethod
    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True if this constraint is satisfied by the given inferred value."""

    def implies(self, other: Constraint) -> bool:
        """Return True if other holds whenever this constraint holds.

        False when it cannot be shown. Both constraints are taken to be about the
        same values: the caller checks that their subject is not assigned between
        the two tests (see ``conditions_imply``).
        """
        return (
            type(other) is type(self)
            and other.negate == self.negate
            and _same_expression(other.node, self.node)
            and self._same_arguments(other)
        )

    def _same_arguments(self, other: Self) -> bool:
        """Return True if other has the same arguments as this constraint, besides
        its subject. other is of the same type.
        """
        return True


class NoneConstraint(Constraint):
    """Represents an "is None" or "is not None" constraint."""

    CONST_NONE: nodes.Const = nodes.Const(None)

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node matched from expr, if expr matches
        the constraint pattern.

        Negate the constraint based on the value of negate.
        """
        if isinstance(expr, nodes.Compare) and len(expr.ops) == 1:
            left = expr.left
            op, right = expr.ops[0]
            if op in {"is", "is not"} and (
                _matches(left, node) and _matches(right, cls.CONST_NONE)
            ):
                negate = (op == "is" and negate) or (op == "is not" and not negate)
                return cls(node=node, negate=negate)

        return None

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True if this constraint is satisfied by the given inferred value."""
        # Assume true if uninferable
        if inferred is util.Uninferable:
            return True

        # Return the XOR of self.negate and matches(inferred, self.CONST_NONE)
        return self.negate ^ _matches(inferred, self.CONST_NONE)

    def implies(self, other: Constraint) -> bool:
        """``x is None`` also means ``not x``, and ``x != <constant>`` for any
        constant other than None.
        """
        if super().implies(other):
            return True
        if (
            self.negate
            or not other.negate
            or not _same_expression(other.node, self.node)
        ):
            return False
        if isinstance(other, BooleanConstraint):
            return True
        return (
            isinstance(other, EqualityConstraint)
            and isinstance(other.operand, nodes.Const)
            and other.operand.value is not None
        )


class BooleanConstraint(Constraint):
    """Represents an "x" or "not x" constraint."""

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node if expr is node, else return None.

        ``not x`` is matched by ``_match_constraint``, which flips negate.
        """
        if _matches(expr, node):
            return cls(node=node, negate=negate)

        return None

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True for uninferable results, or depending on negate flag:

        - negate=False: satisfied if boolean value is True
        - negate=True: satisfied if boolean value is False
        """
        inferred_booleaness = inferred.bool_value(context.clone())
        if inferred is util.Uninferable or inferred_booleaness is util.Uninferable:
            return True

        return self.negate ^ inferred_booleaness


class TypeConstraint(Constraint):
    """Represents an "isinstance(x, y)" constraint."""

    def __init__(
        self, node: nodes.NodeNG, classinfo: nodes.NodeNG, negate: bool
    ) -> None:
        super().__init__(node=node, negate=negate)
        self.classinfo = classinfo

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node if expr matches the
        "isinstance(x, y)" pattern. Else, return None.
        """
        is_instance_call = (
            isinstance(expr, nodes.Call)
            and isinstance(expr.func, nodes.Name)
            and expr.func.name == "isinstance"
            and not expr.keywords
            and len(expr.args) == 2
        )
        if is_instance_call and _matches(expr.args[0], node):
            return cls(node=node, classinfo=expr.args[1], negate=negate)

        return None

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True for uninferable results, or depending on negate flag:

        - negate=False: satisfied when inferred is an instance of the checked types.
        - negate=True: satisfied when inferred is not an instance of the checked types.
        """
        if inferred is util.Uninferable:
            return True

        # This method is called once per inferred value, with the same context.
        # Use a clone: inferring the classinfo pushes it onto the context's
        # inference path but only its first value is consumed, so nothing is
        # cached and a reused context would make the classinfo uninferable
        # from the second call on.
        context = context.clone()
        try:
            types = helpers.class_or_tuple_to_container(self.classinfo, context)
            matches_checked_types = helpers.object_isinstance(inferred, types, context)

            if matches_checked_types is util.Uninferable:
                return True

            return self.negate ^ matches_checked_types
        except (InferenceError, AstroidTypeError, MroError):
            return True

    def _same_arguments(self, other: Self) -> bool:
        return _same_expression(other.classinfo, self.classinfo)

    def implies(self, other: Constraint) -> bool:
        """``isinstance(x, A)`` also means ``isinstance(x, (A, B))``, and
        ``not isinstance(x, (A, B))`` means ``not isinstance(x, A)``.

        Subclasses are not considered: that would need inference.
        """
        if super().implies(other):
            return True
        if not (
            isinstance(other, TypeConstraint)
            and other.negate == self.negate
            and _same_expression(other.node, self.node)
        ):
            return False
        if self.negate:
            return _classinfo_within(other.classinfo, self.classinfo)
        return _classinfo_within(self.classinfo, other.classinfo)


class CallableConstraint(Constraint):
    """Represents a "callable(x)" constraint."""

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node if expr matches the "callable(x)"
        pattern. Else, return None.
        """
        is_callable_call = (
            isinstance(expr, nodes.Call)
            and isinstance(expr.func, nodes.Name)
            and expr.func.name == "callable"
            and not expr.keywords
            and len(expr.args) == 1
        )
        if is_callable_call and _matches(expr.args[0], node):
            return cls(node=node, negate=negate)

        return None

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True for uninferable results, or depending on negate flag:

        - negate=False: satisfied when inferred is callable.
        - negate=True: satisfied when inferred is not callable.
        """
        if inferred is util.Uninferable:
            return True

        # A base class that cannot be inferred may define __call__.
        if isinstance(inferred, bases.Instance) and not helpers.has_known_bases(
            inferred._proxied, context
        ):
            return True

        return self.negate ^ inferred.callable()


class EqualityConstraint(Constraint):
    """Represents a "==" or "!=" constraint."""

    def __init__(self, node: nodes.NodeNG, operand: nodes.NodeNG, negate: bool) -> None:
        super().__init__(node=node, negate=negate)
        self.operand = operand

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node if expr matches one of these patterns:

        - "node == operand" or "operand == node": use given negate value
        - "node != operand" or "operand != node": flip negate value

        Return None if no pattern matches.
        """
        if isinstance(expr, nodes.Compare) and len(expr.ops) == 1:
            left = expr.left
            op, right = expr.ops[0]
            matches_left = _matches(left, node)

            if op in {"==", "!="} and (matches_left or _matches(right, node)):
                operand = right if matches_left else left
                negate = (op == "==" and negate) or (op == "!=" and not negate)
                return cls(node=node, operand=operand, negate=negate)

        return None

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True for uninferable/ambiguous results, or depending on negate flag:

        - negate=False: satisfied when both operands are equal.
        - negate=True: satisfied when both operands are not equal.

        Only comparisons between constants and callables are supported.
        """
        if inferred is util.Uninferable:
            return True

        operand_inferred = util.safe_infer(self.operand, context)
        if operand_inferred is util.Uninferable or operand_inferred is None:
            return True

        if isinstance(inferred, nodes.Const) and isinstance(
            operand_inferred, nodes.Const
        ):
            return self.negate ^ (inferred.value == operand_inferred.value)

        if inferred.callable() and operand_inferred.callable():
            return self.negate ^ (inferred is operand_inferred)

        return True

    def _same_arguments(self, other: Self) -> bool:
        return _same_expression(other.operand, self.operand)

    def implies(self, other: Constraint) -> bool:
        """``x == <constant>`` also means ``x != <another constant>``, and
        ``x is not None`` when the constant is not None.

        This assumes that x compares like the constants it is compared with: an
        object whose ``__eq__`` returns True for anything would not.
        """
        if super().implies(other):
            return True
        if (
            self.negate
            or not other.negate
            or not isinstance(self.operand, nodes.Const)
            or not _same_expression(other.node, self.node)
        ):
            return False
        if isinstance(other, NoneConstraint):
            return self.operand.value is not None
        return (
            isinstance(other, EqualityConstraint)
            and isinstance(other.operand, nodes.Const)
            # 1 == 1.0 == True: equal values are not different constants.
            and other.operand.value != self.operand.value
        )


class _CompoundConstraint(Constraint):
    """Represents an "x and y" or "x or y" constraint."""

    def __init__(
        self,
        node: nodes.NodeNG,
        op: str,
        children: list[Constraint],
        negate: bool,
    ) -> None:
        super().__init__(node=node, negate=negate)
        self.op = op
        self.children = children

    @classmethod
    def match(
        cls, node: _NameNodes, expr: nodes.NodeNG, negate: bool = False
    ) -> Self | None:
        """Return a new constraint for node if expr matches an "x and y" or
        "x or y" pattern.

        Return None if expr is not a supported boolean expression, or if any
        operand does not match a constraint pattern.
        """
        if not (isinstance(expr, nodes.BoolOp) and expr.op in {"and", "or"}):
            return None

        children: list[Constraint] = []
        for value in expr.values:
            matches = list(_match_constraint(node, value, negate))
            if not matches:
                return None
            children.extend(matches)

        return cls(node=node, op=expr.op, children=children, negate=negate)

    def satisfied_by(
        self, inferred: InferenceResult, context: InferenceContext
    ) -> bool:
        """Return True for uninferable results, or depending on op and negate:

        - negate=False: all children must be satisfied for "and", or any for "or".
        - negate=True: any child must be satisfied for "and", or all for "or".
        """
        if inferred is util.Uninferable:
            return True

        results = (
            constraint.satisfied_by(inferred, context) for constraint in self.children
        )

        strict = (self.op == "and") ^ self.negate
        return all(results) if strict else any(results)


@dataclass(frozen=True, slots=True)
class PathCondition:
    """A condition known to hold, or known not to hold, where a node runs."""

    owner: nodes.NodeNG
    """The node the condition comes from: an ``if``, ``while`` or conditional
    expression, a boolean operation, a comprehension condition, or an ``assert``.
    """
    test: nodes.NodeNG
    """The expression that was tested."""
    holds: bool
    """True if ``test`` was truthy on every path reaching the node, False if it
    was falsy.
    """


_PURE_BUILTINS = frozenset(("callable", "hasattr", "isinstance", "issubclass", "len"))
"""Builtins that give the same result when called again on the same values."""


def constraint_from_test(test: nodes.NodeNG, negate: bool = False) -> Constraint | None:
    """Return the constraint that test being truthy, or falsy with negate, puts
    on the values it reads, whatever their names.

    ``a and b`` and ``a or b`` give a compound constraint, even if a and b are
    about different names. A test that matches no constraint pattern gives a
    ``BooleanConstraint`` on the test itself: it is only known to be truthy,
    which is still enough to compare it with the same test elsewhere.

    Return None if the test depends on a call, other than to the builtins in
    ``_PURE_BUILTINS``: calling again may give another result.
    """
    match test:
        case nodes.UnaryOp(op="not"):
            return constraint_from_test(test.operand, not negate)
        case nodes.NamedExpr():
            # The condition is about the name it binds, whatever the value was.
            return BooleanConstraint(node=test.target, negate=negate)
        case nodes.BoolOp():
            children = [constraint_from_test(value, negate) for value in test.values]
            if None in children:
                return None
            return _CompoundConstraint(
                node=test, op=test.op, children=children, negate=negate
            )
    if _has_call(test):
        return None
    if (subject := _subject(test)) is not None:
        for constraint in _match_constraint(subject, test, negate):
            return constraint
    return BooleanConstraint(node=test, negate=negate)


def conditions_imply(
    premises: Iterable[PathCondition], conclusions: Iterable[PathCondition]
) -> bool:
    """Return True if the premises make all the conclusions hold.

    A premise is used only if the names and attributes it reads cannot change
    between it and any conclusion (see ``condition_may_change``): then the
    same test gives the same value in both places. The parts of a premise
    that depend on a call are left out. A conclusion that depends on one
    cannot be shown.

    For instance, with ``get_path_conditions``: the conditions where a name is
    used imply the conditions under which it was assigned.
    """
    conclusions = list(conclusions)
    wanted = _Conjunction()
    for conclusion in conclusions:
        constraint = constraint_from_test(conclusion.test, not conclusion.holds)
        if constraint is None:
            return False
        wanted.add(constraint)
    known = _Conjunction()
    for premise in premises:
        if any(_changes_between(premise, conclusion) for conclusion in conclusions):
            continue
        for test, negate in _conjuncts(premise.test, not premise.holds):
            if (constraint := constraint_from_test(test, negate)) is not None:
                known.add(constraint)
    return known.implies(wanted)


def _conjuncts(test: nodes.NodeNG, negate: bool) -> Iterator[tuple[nodes.NodeNG, bool]]:
    """Split ``a and b`` holding, or ``a or b`` failing, into the tests that
    each hold or fail, as ``(test, negate)``.
    """
    if isinstance(test, nodes.UnaryOp) and test.op == "not":
        yield from _conjuncts(test.operand, not negate)
    elif isinstance(test, nodes.BoolOp) and (test.op == "and") != negate:
        for value in test.values:
            yield from _conjuncts(value, negate)
    else:
        yield test, negate


def _changes_between(condition: PathCondition, other: PathCondition) -> bool:
    """Return True if a name read by the test that runs first may be assigned
    before the other test is done: they may not be about the same values.
    """
    first, second = condition, other
    if (first.test.lineno, first.test.col_offset) > (
        second.test.lineno,
        second.test.col_offset,
    ):
        first, second = second, first
    return condition_may_change(first.test, first.owner, second.test)


@dataclass
class _Conjunction:
    """Constraints that all hold: single constraints, and disjunctions of
    conjunctions of which at least one holds.
    """

    constraints: list[Constraint] = field(default_factory=list)
    disjunctions: list[list[_Conjunction]] = field(default_factory=list)

    def add(self, constraint: Constraint) -> None:
        if not isinstance(constraint, _CompoundConstraint):
            self.constraints.append(constraint)
        elif (constraint.op == "and") != constraint.negate:
            # The children carry the negation already: ``not (a or b)`` has
            # children ``not a`` and ``not b``, which must all hold.
            for child in constraint.children:
                self.add(child)
        else:
            alternatives = []
            for child in constraint.children:
                alternative = _Conjunction()
                alternative.add(child)
                alternatives.append(alternative)
            self.disjunctions.append(alternatives)

    def implies(self, other: _Conjunction) -> bool:
        """Return True if these constraints make all of other's hold."""
        return all(
            self._implies_constraint(wanted) for wanted in other.constraints
        ) and all(
            self._implies_disjunction(disjunction) for disjunction in other.disjunctions
        )

    def _implies_constraint(self, wanted: Constraint) -> bool:
        # Contradictory constraints: no path has them all, a case that cannot
        # happen.
        if self._contradictory() or any(
            known.implies(wanted) for known in self.constraints
        ):
            return True
        # Or by cases: ``(a and b) or (a and c)`` implies ``a``.
        return any(
            all(
                self._assuming(index, case)._implies_constraint(wanted)
                for case in cases
            )
            for index, cases in enumerate(self.disjunctions)
        )

    def _implies_disjunction(self, disjunction: list[_Conjunction]) -> bool:
        """Return True if one of the alternatives in disjunction holds."""
        if any(self.implies(alternative) for alternative in disjunction):
            return True
        # Reason by cases on one of our own disjunctions: it is enough that
        # each of its alternatives implies one of the wanted ones.
        return any(
            all(
                any(
                    self._assuming(index, case).implies(alternative)
                    for alternative in disjunction
                )
                for case in cases
            )
            for index, cases in enumerate(self.disjunctions)
        )

    def _contradictory(self) -> bool:
        """Return True if one of these constraints rules out another, as ``a``
        and ``not a``, or ``x == 1`` and ``x == 2``.
        """
        return any(
            known.implies(_negated(other))
            for known in self.constraints
            for other in self.constraints
        )

    def _assuming(self, index: int, case: _Conjunction) -> _Conjunction:
        """These constraints, with the disjunction at index replaced by case."""
        return _Conjunction(
            constraints=[*self.constraints, *case.constraints],
            disjunctions=[
                *self.disjunctions[:index],
                *self.disjunctions[index + 1 :],
                *case.disjunctions,
            ],
        )


def _walk_conditions(
    expr: nodes.NodeNG,
    frame: nodes.LocalsDictNodeNG,
    guards_key: str | None,
    stop_at_deferred: bool,
) -> Iterator[tuple[nodes.NodeNG, nodes.NodeNG, bool]]:
    """Yield ``(owner, test, holds)`` for each condition surrounding expr in frame.

    ``guards_key`` selects the asserts and ifs preceding each statement in its
    block: those reading that name, or all of them for None. The test of an if
    guard is yielded as not holding: the caller decides whether its body lets a
    path through (the owner is an ``If`` that is not an ancestor of expr).

    Guards before a function, lambda, class or generator expression do not
    constrain its body: it may run later, after a reassignment. With
    ``stop_at_deferred``, the conditions around it are not collected either.
    """
    current_node: nodes.NodeNG | None = expr
    collect_guards = True
    while current_node is not None and current_node is not frame:
        parent = current_node.parent

        if isinstance(
            current_node,
            (nodes.FunctionDef, nodes.Lambda, nodes.ClassDef, nodes.GeneratorExp),
        ):
            if stop_at_deferred:
                return
            collect_guards = False
        elif collect_guards and current_node.is_statement:
            for guard in _preceding_guards(current_node).get(guards_key, ()):
                yield guard, guard.test, isinstance(guard, nodes.Assert)

        if isinstance(parent, (nodes.If, nodes.IfExp)):
            branch, _ = parent.locate_child(current_node)
            if branch in {"body", "orelse"}:
                yield parent, parent.test, branch == "body"
        elif isinstance(parent, nodes.BoolOp):
            # Later operands are evaluated only if all preceding ones are
            # truthy for "and", or all falsy for "or".
            index = parent.values.index(current_node)
            for previous_value in parent.values[:index]:
                yield parent, previous_value, parent.op == "and"
        elif isinstance(parent, nodes.Comprehension):
            try:
                index = parent.ifs.index(current_node)
            except ValueError:
                pass
            else:
                # Preceding conditions of the same generator guard this condition.
                for if_expr in parent.ifs[:index]:
                    yield if_expr, if_expr, True
        elif isinstance(
            parent, (nodes.ListComp, nodes.SetComp, nodes.DictComp, nodes.GeneratorExp)
        ):
            branch, _ = parent.locate_child(current_node)
            if branch == "generators":
                # Conditions guard the iterables of all later generators.
                index = parent.generators.index(current_node)
                generators = parent.generators[:index]
            else:  # elt, key or value: guarded by all conditions
                generators = parent.generators
            for comprehension in generators:
                for if_expr in comprehension.ifs:
                    yield if_expr, if_expr, True
        current_node = parent


def get_constraints(
    expr: _NameNodes, frame: nodes.LocalsDictNodeNG
) -> dict[nodes.NodeNG, set[Constraint]]:
    """Returns the constraints for the given expression.

    The returned dictionary maps the node where the constraint was generated to the
    corresponding constraint(s).

    Constraints are computed statically by analysing the code surrounding expr.
    Currently this only supports constraints generated from if conditions,
    comprehension conditions, preceding operands in boolean operations, and
    preceding guard statements: asserts, ifs whose body ends with a return, raise,
    continue or break, and ifs whose body assigns expr.
    """
    name = (
        expr.attrname
        if isinstance(expr, (nodes.Attribute, nodes.AssignAttr))
        else expr.name
    )
    constraints_mapping: dict[nodes.NodeNG, set[Constraint]] = {}
    for owner, test, holds in _walk_conditions(
        expr,
        frame,
        guards_key=name,
        stop_at_deferred=False,
    ):
        if (constraints := set(_match_constraint(expr, test, invert=not holds))) and (
            not _is_guard_if(owner, expr) or not _lets_through(owner.body, expr)
        ):
            constraints_mapping.setdefault(owner, set()).update(constraints)
    return constraints_mapping


def get_path_conditions(
    node: nodes.NodeNG,
    frame: nodes.LocalsDictNodeNG | None = None,
    *,
    still_holding: bool = True,
) -> list[PathCondition]:
    """Return the conditions that still hold, or still fail, where node runs.

    They come from the enclosing ``if``, ``elif`` and ``else`` branches and
    conditional expressions, the preceding operands of boolean operations,
    comprehension conditions, and the asserts and exiting ifs (``if x: return``)
    before node in its blocks, up to frame (by default, the frame of node).

    Unlike ``get_constraints``, they are not limited to the conditions on one
    name. A condition is left out if node is in a function, lambda, class or
    generator expression defined under it, which can run later. With
    ``still_holding``, it is also left out if a name or attribute it reads may
    be assigned after it is tested and before node runs; without, the caller
    decides with ``condition_may_change``: the test held when it ran, which is
    enough to compare it with another test. Calls in a test are not tracked:
    their result may differ when called again.

    The innermost conditions come first.
    """
    if frame is None:
        frame = node.frame()
    return [
        PathCondition(owner, test, holds)
        for owner, test, holds in _walk_conditions(
            node,
            frame,
            guards_key=None,
            stop_at_deferred=True,
        )
        if (not _is_guard_if(owner, node) or _exits(owner.body))
        and not (still_holding and condition_may_change(test, owner, node))
    ]


def _is_guard_if(owner: nodes.NodeNG, node: nodes.NodeNG) -> bool:
    """Return True if owner is an if preceding node, not one around it."""
    return isinstance(owner, nodes.If) and not owner.parent_of(node)


def _exits(body: list[nodes.NodeNG]) -> bool:
    """Return True if the code after body cannot be reached from its end."""
    return isinstance(
        body[-1], (nodes.Return, nodes.Raise, nodes.Continue, nodes.Break)
    )


def condition_may_change(
    test: nodes.NodeNG, owner: nodes.NodeNG, node: nodes.NodeNG
) -> bool:
    """Return True if a name or attribute read by test may be assigned after test
    runs and before node is done running.

    owner is the statement or expression test belongs to, as in
    ``PathCondition``: an assignment in a loop around node but not around owner
    can run between them on a later iteration. owner does not have to be around
    node: this also tells whether a condition tested earlier, in a sibling
    ``if``, still has the same value at node. Calls are not tracked.
    """
    start = (test.end_lineno, test.end_col_offset)
    end = _unconstrained_range_end(owner, node)
    if None in start or None in end:
        return True

    def in_range(assignment: nodes.NodeNG) -> bool:
        position = (assignment.lineno, assignment.col_offset)
        return None in position or start < position <= end

    attributes: list[nodes.Attribute] = []
    subscripts: list[nodes.Subscript] = []
    # The target of an assignment expression in test counts as read: the
    # condition is about the value it binds.
    for read in test.nodes_of_class(
        (nodes.Name, nodes.AssignName, nodes.Attribute, nodes.Subscript)
    ):
        if isinstance(read, nodes.Attribute):
            attributes.append(read)
            continue
        if isinstance(read, nodes.Subscript):
            subscripts.append(read)
            continue
        # All the assignments in the scope binding the name, not only those
        # reaching test.
        scope, _ = read.lookup(read.name)
        if any(in_range(assignment) for assignment in scope.locals.get(read.name, ())):
            return True
    frame = node.frame()
    if any(
        in_range(assign_attr) and _same_target(assign_attr, attribute)
        for attribute in attributes
        for assign_attr in frame.nodes_of_class(nodes.AssignAttr)
    ):
        return True
    # ``d[k] = v`` or ``del d[k]`` changes what ``d[k]`` reads.
    return any(
        store.ctx != Context.Load
        and in_range(store)
        and _same_expression(store.value, subscript.value)
        for subscript in subscripts
        for store in frame.nodes_of_class(nodes.Subscript)
    )


def constraint_applies(
    constraint_stmt: nodes.NodeNG, stmt: InferenceResult, expr: _NameNodes
) -> bool:
    """Return True if the constraints generated at constraint_stmt for expr apply
    to the values assigned by stmt.

    They do not apply to an assignment inside constraint_stmt, nor to one that can
    run between constraint_stmt and expr, as in ``if x is None: return``, then
    ``x = None``.
    """
    if constraint_stmt.parent_of(stmt):
        return False
    start = (constraint_stmt.end_lineno, constraint_stmt.end_col_offset)
    position = (stmt.lineno, stmt.col_offset)
    if None in start or None in position or position < start:
        return True
    # A position in another module says nothing about when the assignment runs.
    if stmt.root() is not constraint_stmt.root():
        return True
    end = _unconstrained_range_end(constraint_stmt, expr)
    return None in end or position > end


def _unconstrained_range_end(
    constraint_stmt: nodes.NodeNG, expr: _NameNodes
) -> tuple[int | None, int | None]:
    """Return the position up to which an assignment after constraint_stmt can
    reach expr without running constraint_stmt again.

    That is expr itself, or the end of the outermost loop containing expr but not
    constraint_stmt: an assignment after expr in that loop reaches expr on the next
    iteration.
    """
    end: nodes.NodeNG | None = None
    node = expr.parent
    while (
        node is not None
        and node is not constraint_stmt
        and not node.parent_of(constraint_stmt)
    ):
        if isinstance(node, (nodes.For, nodes.While)):
            end = node
        node = node.parent
    if end is None:
        # The end of expr: an assignment expression inside it runs before it
        # is done.
        return (expr.end_lineno, expr.end_col_offset)
    return (end.end_lineno, end.end_col_offset)


_PRECEDING_GUARDS_ATTR = "_preceding_guards"
"""The attribute caching, on a node, the asserts and ifs preceding each of its child
statements in their block, by the names and attribute names their test reads.

They do not depend on the constrained name, so they are computed once per block.
The cache lives on the tree and not in a module-level mapping: such a mapping
would keep every tree it saw alive, including the many short-lived trees that
brains build on each inference. It lives on the parent and not on each statement:
a new attribute gives a node a ``__dict__`` of its own, and parents are far fewer.
"""


def _lets_through(body: list[nodes.NodeNG], expr: _NameNodes) -> bool:
    """Return True if a value of expr assigned before body can reach the code
    after it.
    """
    if _exits(body):
        return False
    for stmt in body:
        if isinstance(stmt, nodes.Assign):
            targets = stmt.targets
        elif isinstance(stmt, nodes.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
        else:
            continue
        if any(_same_target(target, expr) for target in targets):
            return False
    return True


def _preceding_guards(
    stmt: nodes.NodeNG,
) -> dict[str | None, tuple[nodes.If | nodes.Assert, ...]]:
    """Return the asserts and ifs preceding stmt in its block, by the names and
    attribute names their test reads: a test that does not read a name cannot
    constrain it. The key None gives all of them.
    """
    by_stmt: dict[nodes.NodeNG, dict[str | None, tuple[nodes.If | nodes.Assert, ...]]]
    by_stmt = getattr(stmt.parent, _PRECEDING_GUARDS_ATTR, None)
    if by_stmt is None:
        by_stmt = {}
        setattr(stmt.parent, _PRECEDING_GUARDS_ATTR, by_stmt)
    elif (cached := by_stmt.get(stmt)) is not None:
        return cached
    try:
        stmts = stmt.parent.child_sequence(stmt)
    except AstroidError:
        # A type comment annotation is not a child of its parent.
        stmts = [stmt]
    # Fill the cache for the whole block at once. Statements between two guards
    # share the same mapping.
    guards: dict[str | None, tuple[nodes.If | nodes.Assert, ...]] = {}
    for sibling in stmts:
        by_stmt[sibling] = guards
        if isinstance(sibling, (nodes.If, nodes.Assert)):
            guards = guards.copy()
            for name in (*_read_names(sibling.test), None):
                guards[name] = (*guards.get(name, ()), sibling)
    return by_stmt[stmt]


def _read_names(test: nodes.NodeNG) -> set[str]:
    """Return the names and attribute names that test reads."""
    return {
        node.name if isinstance(node, nodes.Name) else node.attrname
        for node in test.nodes_of_class((nodes.Name, nodes.Attribute))
    }


def _same_target(target: nodes.NodeNG, expr: _NameNodes) -> bool:
    """Return True if target assigns the name or attribute that expr reads."""
    if isinstance(target, nodes.AssignName) and isinstance(expr, nodes.Name):
        return target.name == expr.name
    if isinstance(target, nodes.AssignAttr) and isinstance(expr, nodes.Attribute):
        return target.attrname == expr.attrname and _matches(target.expr, expr.expr)
    return False


_CONSTRAINTS_BY_NODE_TYPE: dict[type[nodes.NodeNG], tuple[type[Constraint], ...]] = {
    nodes.Attribute: (BooleanConstraint,),
    nodes.BoolOp: (_CompoundConstraint,),
    nodes.Call: (TypeConstraint, CallableConstraint),
    nodes.Compare: (NoneConstraint, EqualityConstraint),
    nodes.Name: (BooleanConstraint,),
    # No nodes.UnaryOp entry: _match_constraint handles ``not`` itself, by matching
    # the operand with the inversion flipped, so that any constraint can be negated.
}
"""Constraint types that can match each expression node type."""


def _matches(node1: nodes.NodeNG | bases.Proxy, node2: nodes.NodeNG) -> bool:
    """Returns True if the two nodes match."""
    if isinstance(node1, nodes.Name) and isinstance(node2, nodes.Name):
        return node1.name == node2.name
    if isinstance(node1, nodes.Attribute) and isinstance(node2, nodes.Attribute):
        return node1.attrname == node2.attrname and _matches(node1.expr, node2.expr)
    if isinstance(node1, nodes.Const) and isinstance(node2, nodes.Const):
        return node1.value == node2.value

    return False


def _negated(constraint: Constraint) -> Constraint:
    """Return the opposite of a constraint that is not compound."""
    opposite = copy.copy(constraint)
    opposite.negate = not constraint.negate
    return opposite


def _same_expression(node1: nodes.NodeNG, node2: nodes.NodeNG) -> bool:
    """Return True if the two expressions read the same.

    A name and the target of an assignment expression binding it are the same.
    ``1`` and ``1.0`` are not, even if equal.
    """
    if isinstance(node1, nodes.Const) and isinstance(node2, nodes.Const):
        return type(node1.value) is type(node2.value) and node1.value == node2.value
    if isinstance(node1, (nodes.Name, nodes.AssignName)) and isinstance(
        node2, (nodes.Name, nodes.AssignName)
    ):
        return node1.name == node2.name
    return type(node1) is type(node2) and node1.as_string() == node2.as_string()


def _classinfo_within(classinfo: nodes.NodeNG, other: nodes.NodeNG) -> bool:
    """Return True if every class in classinfo is in other, as written."""
    classes = classinfo.elts if isinstance(classinfo, nodes.Tuple) else [classinfo]
    others = other.elts if isinstance(other, nodes.Tuple) else [other]
    return all(any(_same_expression(c, o) for o in others) for c in classes)


def _subject(test: nodes.NodeNG) -> nodes.Name | nodes.Attribute | None:
    """Return the name or attribute a single test is about, if any."""
    match test:
        case nodes.Compare(ops=[(_, right)]):
            subject = right if isinstance(test.left, nodes.Const) else test.left
        case nodes.Call(args=[first, *_]):
            subject = first
        case _:
            subject = test
    return subject if isinstance(subject, (nodes.Name, nodes.Attribute)) else None


def _has_call(test: nodes.NodeNG) -> bool:
    """Return True if test calls something that may return another result when
    called again.

    Not a call in the value of an assignment expression: the test is about the
    name it binds. Not a call to a builtin in ``_PURE_BUILTINS``.
    """
    return any(
        not _is_pure_builtin_call(call)
        for call in test.nodes_of_class(nodes.Call, skip_klass=nodes.NamedExpr)
    )


def _is_pure_builtin_call(call: nodes.Call) -> bool:
    if not (isinstance(call.func, nodes.Name) and call.func.name in _PURE_BUILTINS):
        return False
    scope, _ = call.func.lookup(call.func.name)
    return isinstance(scope, nodes.Module) and scope.name == "builtins"


def _match_constraint(
    node: _NameNodes, expr: nodes.NodeNG, invert: bool = False
) -> Iterator[Constraint]:
    """Yields all constraint patterns for node that match."""
    if isinstance(expr, nodes.UnaryOp) and expr.op == "not":
        yield from _match_constraint(node, expr.operand, not invert)
        return
    for constraint_cls in _CONSTRAINTS_BY_NODE_TYPE.get(type(expr), ()):
        constraint = constraint_cls.match(node, expr, invert)
        if constraint:
            yield constraint
