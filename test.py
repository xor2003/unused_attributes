#!/usr/bin/env python
"""Demonstrate reporting for class, instance, and external attribute assignments."""


class Example:
    """Provide a mix of used and unused attributes for the example."""

    class_default = 6
    external_value: int

    def __init__(self) -> None:
        """Create the example's two instance attributes."""
        self.visible_value = 0
        self.unread_value = 1


example = Example()
example.visible_value = 2
example.unread_value = 3
example.external_value = 4
print(example.visible_value)
