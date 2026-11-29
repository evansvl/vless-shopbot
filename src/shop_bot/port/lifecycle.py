"""Allow independent workers while configuration replacement drains existing operations."""

from contextlib import contextmanager
from threading import Condition


class Lifecycle:
    def __init__(self):
        self.condition = Condition()
        self.readers = self.writers = 0
        self.writing = False

    @contextmanager
    def read(self):
        with self.condition:
            self.condition.wait_for(lambda: not self.writing and not self.writers)
            self.readers += 1
        try:
            yield
        finally:
            with self.condition:
                self.readers -= 1
                self.condition.notify_all()

    @contextmanager
    def write(self):
        with self.condition:
            self.writers += 1
            self.condition.wait_for(lambda: not self.writing and not self.readers)
            self.writers -= 1
            self.writing = True
        try:
            yield
        finally:
            with self.condition:
                self.writing = False
                self.condition.notify_all()
