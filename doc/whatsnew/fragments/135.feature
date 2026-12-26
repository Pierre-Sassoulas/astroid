Generator expressions are now inferred as generators, like the result of calling
a generator function, instead of failing to infer: ``(fruit for fruit in basket)``
is a ``bases.Generator`` whose ``parent`` is the ``GeneratorExp`` node, and an
asynchronous one, like ``(fruit async for fruit in basket)``, is a
``bases.AsyncGenerator``. The items are not inferred.

Subscripting a generator, or unpacking it as in ``apple, banana = make_fruits()``,
no longer infers to the ``generator`` class.

Refs #135
