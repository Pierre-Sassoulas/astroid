# Typed unknown values ("some int") — design note

Status: research spike, December 2026. Branch `typed-unknown`, based on `main` at
`575283db`. Recommendation: **go, with limits** (see the end).

## The problem

When astroid cannot compute a value it gives up with `util.Uninferable`, and every bit
of information is lost:

```python
def count_apples(text):
    apples = int(text)      # value unknown, but certainly an int
    more = apples + 1       # main: Uninferable. Wanted: "some int"
    more.append("pear")     # pylint could then say: int has no 'append'
```

A _typed unknown_ is a value whose type is known but whose value is not. It sits between
the two values astroid has today, which gives the simplest abstract-interpretation
lattice (the one pytype uses; mypy and pyright only reason about types, so they never
lose "it's an int"):

```
Const(5)  <  some int  <  Uninferable
(a value)    (a type)     (anything)
```

## What main does today

Measured with a probe script on `main` (`575283db`), `s` being an unknown parameter. The
last column is the prototype branch.

| Expression                    | main                                     | prototype      |
| ----------------------------- | ---------------------------------------- | -------------- |
| `int(s)`                      | `Instance(int)`                          | same           |
| `list(s)`, `dict(s)`          | `Instance(list/dict)`                    | same           |
| `1 if c else int(s)`          | `Const(1), Instance(int)`                | same           |
| `int(s) + 1`, `1 + int(s)`    | Uninferable                              | some int       |
| `int(s) / 2`                  | Uninferable                              | some float     |
| `-int(s)`                     | Uninferable                              | some int       |
| `x = int(s); x += 1`          | Uninferable                              | some int       |
| `int(s) < 3`, `int(s) == 1`   | Uninferable                              | some bool      |
| `int(s).bit_length()`         | **InferenceError**                       | some int       |
| `len(s)`                      | **InferenceError**                       | some int       |
| `str(s)`                      | **`Const('')`** (fake)                   | some str       |
| `str(s) + 'a'`                | **`Const('a')`** (wrong)                 | some str       |
| `'abc'.upper()`               | **`Const('')`** (wrong)                  | some str       |
| `'kiwi'.find('z')`            | **`Const(0)`** (wrong, real value is -1) | some int       |
| `str(s)[0]`                   | InferenceError (`''[0]`)                 | InferenceError |
| `f'{s}'`, `'%s' % s`          | Uninferable                              | Uninferable    |
| `for v in str(s): v`          | Uninferable                              | Uninferable    |
| `'a b'.split()`, `list(s)[0]` | InferenceError                           | InferenceError |
| `def f(s: str): s`            | Uninferable                              | Uninferable    |

Findings:

1. **astroid already produces typed unknowns.** Calling a builtin class with arguments
   it cannot evaluate falls back to `ClassDef.infer_call_result`, which gives
   `Instance(<builtin ClassDef>)`. `.pyi` stubs (#3078) do the same for a function
   annotated `-> int` with a placeholder body (`FunctionDef.infer_call_result` →
   `protocols.infer_instance_from_annotation`), and for stub assignments `x: int = ...`.
   Joins at `if`/`else` keep both results (`Const(1), Instance(int)`).
2. **The information is lost at each operation**, always for the same reason: the
   builtins module is built by introspection (`raw_building.py`), so `int.__add__` or
   `int.bit_length` is a `FunctionDef` with an empty body.
   - Binary and unary operations find the dunder, call it, and
     `FunctionDef.infer_call_result` yields Uninferable for an empty builtin dunder;
     `OperatorNode._infer_binary_operation` then collapses the result to Uninferable.
   - A non-dunder builtin method (`bit_length`) raises `InferenceError` ("The function
     does not have any return statements"): worse than Uninferable.
   - `Compare._do_compare` goes through `ast.literal_eval(node.as_string())`, which only
     works for literals.
   - `len()` raises `InferenceError` when the length is unknown.
3. **str already has a typed unknown, encoded as a fake value.** `infer_str` falls back
   to `Const('')`, and the brain replaces the str/bytes methods by Python code returning
   `''`, `b''` or `0` (`STR_CLASS` / `BYTES_CLASS` in `brain_builtin_inference.py`). So
   checkers see a _known_ value that is wrong: `str(s) + 'a'` is `'a'`, `str(s)[0]`
   fails on `''[0]`, and pylint emits a false positive on `open(path, str(mode))`:
   `"" is not a valid mode for open. (bad-open-mode)`. The same brain adds a `decode`
   method to `str`, which does not exist in Python 3 (hides a `no-member`).
4. **Pitfall: `nodes.Const` is a subclass of `bases.Instance`**, and so are the
   container nodes. `isinstance(x, Instance) and x.qname() == "builtins.int"` is true
   for `Const(2)`. My first version of the prototype made `2 + 3` infer to "some int"
   because of this. The test must be `type(x) is bases.Instance`.
5. **`safe_infer` in pylint compares `pytype()`**, which is `builtins.int` for both
   `Const(1)` and `Instance(int)`. So `safe_infer` of `1 if c else int(s)` returns
   `Const(1)`, already on main. Typed unknowns make this case more frequent (the other
   branch used to be Uninferable, which made `safe_infer` return `None`). It is the same
   "pick one possible value" semantics `safe_infer` already has for `1 if c else 2`, so
   I did not change it, but a checker that treats the result of `safe_infer` as _the_
   value must not read an `Instance` of a builtin as one.

## 1. Representation

**Reuse `bases.Instance(<builtin ClassDef>)`.** No new class.

- astroid already creates it (finding 1) and pylint already handles it: `no-member`,
  `not-callable`, `invalid-sequence-index`, `isinstance` constraints work on it today,
  because a user class instance `Fruit()` has exactly the same semantics: a type, no
  value. A new class would need every checker to learn it.
- Attribute lookup, `BoundMethod`, `helpers.object_type`, `object_isinstance`,
  `TypeConstraint`, `NoneConstraint` and `BooleanConstraint` (whose `bool_value` stays
  Uninferable) all work unchanged and give correct answers.
- **Known value vs known type only**: a known value is a `Const` / `List` / `Tuple` /
  `Dict` / `Set` node; a known type only is an exact `bases.Instance` whose class is in
  `builtins`. The prototype has `protocols.is_typed_unknown()` for the scalars. A PR
  should make it public (`astroid.util` or a property on `Instance`) and document it,
  because the `isinstance` pitfall (finding 4) will bite checker authors too.
- **Relation to Uninferable**: Uninferable accepts any attribute and any call (top of
  the lattice). A typed unknown only accepts what its class defines, so it is strictly
  more information. It is never "less safe" than Uninferable for code that already
  handles user class instances. `constraint.py` treats it like any instance: an
  `isinstance(x, str)` guard on `x = int(s)` is correctly pruned.

## 2. Operations, and where return types come from

| Operation                                                     | Prototype      | How                                                   |
| ------------------------------------------------------------- | -------------- | ----------------------------------------------------- |
| `+ - * / // % & \| ^ << >> @`, augmented                      | yes            | operator applied to sample values                     |
| `**`                                                          | Uninferable    | type depends on the sign of the exponent              |
| `str % anything`, `bytes % ...`                               | yes            | always str / bytes                                    |
| unary `- + ~ not`                                             | yes            | sample values                                         |
| comparisons, chained                                          | yes            | some bool; a later known `False` still gives `False`  |
| int / float methods                                           | 7 methods      | annotated placeholder methods (below)                 |
| str / bytes methods                                           | the brain's 22 | same, replacing the fake values                       |
| `len()`                                                       | yes            | some int, for an unknown value or a builtin container |
| `str()`                                                       | yes            | some str (`str()` with no argument stays `''`)        |
| subscripts (`str[i]`, `bytes[i]`)                             | no             | easy: table, `list[i]` needs element types            |
| iteration over str / bytes                                    | no             | easy                                                  |
| f-strings                                                     | no             | trivial: a `JoinedStr` is always a str                |
| `abs`, `round`, `min`, `sum`, `ord`, `chr`, `repr`, `hash`... | no             | builtin function table                                |
| parameter annotations `s: str`                                | no             | see below                                             |

**Operators: sample values instead of a table.** Each scalar type gets a sample value
(`True`, `1`, `1.0`, `1j`, `'a'`, `b'a'`) and the real operator runs on them:
`type(1 / 1)` is `float`, `'a' * 1` is a str, `'a' + 1` raises `TypeError`, which
becomes `NotImplemented` and then the usual `BadBinaryOperationMessage`. Python itself
is the table, so there is nothing to keep in sync, and numeric promotion and `bool`
arithmetic come for free. Exceptions: `**` (value-dependent type) and `%` on str/bytes
(the sample `'a' % 1` raises, a real format string does not). Only the sample values are
used, never the operands' real values, so nothing large is ever built.

**Methods: annotated placeholder methods.** The brain already replaces str methods with
Python code. The prototype writes them like a stub, `def upper(self) -> str: ...`, and
`FunctionDef.infer_call_result` now applies the existing stub rule (placeholder body +
return annotation → instance of the annotated class) to functions of the `builtins`
module too. This reuses the `.pyi` code path, so a later typeshed import plugs into the
same place.

**Where should return types come from?**

- _Hand-written brain stubs_ (prototype): enough for a first PR, reviewable, no
  dependency.
- _Generated from typeshed by an offline script, committed_ (recommended next step). In
  mypy's bundled `builtins.pyi` (2458 lines, 254 `@overload`), 46 of 59 `int` methods,
  34/44 `float`, 55/65 `str` and 49/61 `bytes` have a single definition with a plain
  builtin return type. The script would emit the brain stubs above and skip the rest.
  Containers are worse (4 of 20 `dict` methods): their return types are generic.
- _Reading typeshed at runtime_: not now. It needs overload resolution, `TypeVar` and
  `Self` substitution, `Literal`, `sys.version_info` branches and protocols
  (`SupportsIndex`). `infer_instance_from_annotation` only handles a plain class (and a
  few `typing` aliases). It is a separate project, and bundling typeshed (or depending
  on `typeshed_client`) is a packaging decision for the maintainers.

**Annotations as a second source** (`def f(s: str)` → some str when nothing else is
known): in scope for the design, not prototyped. It plugs into `Arguments` inference
next to the `.pyi` rule, but needs care: an annotation is a promise, not a fact (`Any`,
protocols, `Optional[str]` → `{None, some str}`, generics, wrong annotations), and a
parameter annotated `int` may receive a `bool`, so an `isinstance(x, bool)` constraint
must not prune it. It is also the source with by far the largest potential (measured in
[Performance](#5-performance): 975 uses of parameters with a plain scalar annotation in
3 projects, against 1 654 typed unknowns in total today), and the change with the
largest effect on pylint messages, so it should come after the operations above are
solid.

## 3. Unions

`x = 1 if c else str(s).strip()` gives `[Const(1), some str]` on the prototype (main:
`[Const(1), Const('')]`, a fake value). This fits the existing multi-result inference: a
typed unknown replaces an Uninferable (or a fake `Const`) one for one, so the number of
results does not grow. `a + b` with 3 results each gives 5 results on both main and the
prototype. On 3 real projects (below), the number of `safe_infer` calls that end
ambiguous or in an error _went down_ (17428 → 16850). I did not check whether any node
hits `max_inferable_values`. Identical typed unknowns are not deduplicated
(`some int, some int`); worth doing in the PR if it shows up.

## 4. Effect on pylint

Measured with a pylint `main` worktree (`6c42bb6e3`) using the astroid branch.

- **Functional tests**: no difference at any step of the prototype, including the str
  change. Main and the branch both give 1002 passed, 1 failed
  (`deprecated_stdlib_py314`, already failing on Python 3.14 without the change).
- **Full pylint test suite** (`tests/`, without primer and benchmark, `-n 4`): the same
  failures with and without the branch
  (`test_worker_initialize_reregisters_custom_plugins`, `invalid_all_format_valid_5/6`,
  `deprecated_stdlib_py314`, plus `undefined_variable_typing` failing once on main only:
  test-order flakes under xdist).
- **Targeted probe file** (`os.getenv`, `open`, logging, formatting, constant tests,
  indexes, calls, joins), main vs branch:
  - fixed false positive: `open(path, str(mode))` no longer says
    `"" is not a valid mode`.
  - fixed false negatives: `(int(s) + 1).append(3)` and `(int(s) * 2).upper()` now give
    `no-member`; `basket[int(s) / 2]` now gives `invalid-sequence-index` (a float
    index).
  - **new false positives** (3): `invalid-envvar-default` / `invalid-envvar-value` on
    `os.getenv("APPLE", str(count))` and `os.getenv(str(name))`.
    `StdlibChecker._check_invalid_envvar_value` emits for anything that is not a
    `Const`; it must accept an `Instance` of `str`. This is a pylint fix to land before
    the astroid str change.
- **pylint on pluggy, pytest and django/db**: no message difference (details in
  [Performance](#5-performance)). The new messages above need code shapes that are rare
  in these projects.
- `unsupported-binary-operation` is disabled in pylint (`_visit_binop`, pylint#6359), so
  the `BadBinaryOperationMessage` that typed operations now produce (`int(s) + 'a'`) is
  invisible for now. Typed unknowns are a reason to reconsider that check.

The general risk is a checker that does `isinstance(inferred, nodes.Const)` and treats
"anything else" as an error, as the envvar check does. Checkers that do "Const or skip"
just keep skipping. An audit of `else` branches after `isinstance(..., nodes.Const)`
should be part of the pylint side of the rollout.

## 5. Performance

All runs are on the same laptop (8 cores, 15 GB, other work running, so expect about ±10
% noise), Python 3.14, astroid `main` vs the branch, alternating.

**astroid walk-and-infer benchmark.** Same shape as
`tests/benchmarks/test_bench_endtoend.py` (parse, walk, `safe_infer`), but on local
checkouts so it needs no network: pytest `src/_pytest`, django `django/db`, pluggy (215
files). I also infer `BinOp`, `Compare`, `UnaryOp` and `Subscript`. Best of 3, two
rounds:

|        | round 1 | round 2 | max RSS |
| ------ | ------- | ------- | ------- |
| main   | 16.70 s | 17.49 s | 482 MB  |
| branch | 15.97 s | 16.61 s | 479 MB  |

No slowdown visible within the noise: an operation that used to call a dunder and fail
now does a dict lookup and one Python operation on two small values.

**What inference gives, same 138 060 `safe_infer` calls:**

| Result                                    | main   | branch |
| ----------------------------------------- | ------ | ------ |
| typed unknown (builtin scalar `Instance`) | 121    | 1 654  |
| `Const`                                   | 4 067  | 3 184  |
| Uninferable                               | 64 069 | 63 993 |
| ambiguous or error (`None`)               | 17 428 | 16 850 |
| other (classes, functions, instances...)  | 52 375 | 52 379 |

This answers "through how much of inference": the gain comes from replacing fake `Const`
values (−883) and errors (−578), not from Uninferable (−76). Typed unknowns need a
_source_, and without annotations there are few (`int()`, `str()`, `len()`, methods of
known values). Of the 30 136 `Name` uses that infer to Uninferable, 12 132 are
parameters; 4 690 of those are annotated, 975 with a plain `int`, `str`, `float`, `bool`
or `bytes`. So parameter annotations are the source that would make typed unknowns
matter at scale, and the operations prototyped here are what makes such a source useful.

**pylint on 3 projects** (`-j1`, one project at a time; a first try with `-j4` on all
three was killed by the system for lack of memory, because of other work on the
machine):

| Project              | main            | branch          | Message diff       |
| -------------------- | --------------- | --------------- | ------------------ |
| pluggy               | 1.83 s, 101 MB  | 1.82 s, 100 MB  | none               |
| pytest `src/_pytest` | 13.83 s, 253 MB | 13.96 s, 253 MB | none (see below)   |
| django `django/db`   | 18.71 s, 268 MB | 18.53 s, 267 MB | none (5 316 lines) |

On pytest, only `cyclic-import` cycles and the snippets of `duplicate-code` differ, and
two runs of `main` differ the same way (33 lines): the enumeration of cycles is not
deterministic. For django, these two messages were disabled.

This is a substitute for the primer, not the primer: 3 projects, chosen because they are
checked out locally.

## 6. Rollout

No opt-in flag for the operations: they change no functional test, and a flag would
double the test matrix for a behaviour that is just "more precise inference". A flag (or
a pylint option) may make sense for annotation-based inference only.

Plan, one small PR each:

1. **astroid: operators on builtin scalars** (binary, augmented, unary, comparisons) and
   a public `is_typed_unknown` helper. No pylint test change.
2. **astroid: annotated placeholder methods in the builtins brain** (the
   `infer_call_result` rule), int/float methods, `len()`.
3. **pylint: accept an `Instance` of `str`** in `invalid-envvar-*`, plus the audit of
   "not a `Const`, so emit" checks.
4. **astroid: str/bytes typed unknowns** replacing the fake `''`/`b''`/`0` values (the
   second commit of the branch). Changes astroid tests that assert the fake values;
   worth a "What's new" entry, as plugins may rely on `Const('')`.
5. **astroid: subscripts, iteration, f-strings, builtin functions** (`abs`, `round`,
   `ord`, ...).
6. **astroid: generate the brain stubs from typeshed** with a committed script,
   replacing the hand-written lists.
7. Later, separately: annotations of parameters as a source, behind an option first.

## Recommendation

**Go, with limits.** The representation is already there and pylint already understands
it; the prototype keeps types through operators, comparisons, methods and `len()`, with
no measurable cost, with a small patch (236 added lines in `astroid/`, many of them the
rewritten brain stubs), no functional test change, one pylint check to fix, and a fix of
an existing false positive. Limits: on its own the gain is modest (1.2 % of inference
results become typed unknowns on 3 projects, mostly replacing fake values and errors);
the payoff comes with annotations as a source, which is a bigger decision. Builtin
scalars only for now; containers need element types (generics), and runtime typeshed or
annotation-based inference are separate projects to decide on later.

## Prototype

Branch `typed-unknown` on `Pierre-Sassoulas/astroid`:

- `Keep the type of builtin scalars whose value is unknown`: `protocols.py`
  (`typed_unknown_binary_op`, `typed_unknown_unary_op`, `typed_unknown_compare`), hooks
  in `OperatorNode._infer_binary_operation`, `UnaryOp._infer_unaryop`, `Compare._infer`;
  the `builtins` rule in `FunctionDef.infer_call_result`; `INT_CLASS` / `FLOAT_CLASS`
  brain stubs; `len()`.
- `Infer str() and str methods to a str whose value is unknown`: `infer_str` fallback
  and annotated `STR_CLASS` / `BYTES_CLASS`.
- Tests: `tests/test_typed_unknown.py`; astroid tests asserting the fake str values were
  updated. Full astroid suite passes serially (2820 passed). New lines are 100% covered
  (lines and branches) by `tests/test_typed_unknown.py`, `tests/brain/test_brain.py` and
  `tests/test_inference.py`.

Not done: a ChangeLog entry (spike), deduplication of identical typed unknowns, the
operations marked "no" above.
