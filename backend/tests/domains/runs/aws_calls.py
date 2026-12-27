"""Record every DynamoDB operation a table's client sends, to prove a dry run writes nothing.

`recorded_operations` hooks botocore's `before-call` event on the client behind a boto3
`Table` (`table.meta.client`), so it sees scans, paginated pages and resource actions alike. `writes` fails
closed: any operation outside the read allowlist counts as a write.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final, Protocol

from botocore.client import BaseClient

READ_OPERATIONS: Final = frozenset({"BatchGetItem", "DescribeTable", "GetItem", "Query", "Scan", "TransactGetItems"})
"""The DynamoDB operations that read and never change a table."""


class _OperationModel(Protocol):
    """The part of botocore's `OperationModel` the recorder reads."""

    @property
    def name(self) -> str:
        """The API operation name, such as `Scan`."""
        ...


@contextmanager
def recorded_operations(client: BaseClient) -> Iterator[list[str]]:
    """Yield a list that collects the name of every DynamoDB operation `client` sends.

    Args:
        client: The client behind a boto3 `Table`, as `table.meta.client`.

    Yields:
        The operation names, in the order they were sent.
    """
    operations: list[str] = []
    events = client.meta.events

    def record(model: _OperationModel, **_: object) -> None:
        """Append the operation about to be sent."""
        operations.append(model.name)

    events.register("before-call.dynamodb.*", record)
    try:
        yield operations
    finally:
        events.unregister("before-call.dynamodb.*", record)


def writes(operations: list[str]) -> list[str]:
    """Return every recorded operation that is not a known read.

    Args:
        operations: Operation names collected by `recorded_operations`.

    Returns:
        The operations outside `READ_OPERATIONS`, in order.
    """
    return [operation for operation in operations if operation not in READ_OPERATIONS]
