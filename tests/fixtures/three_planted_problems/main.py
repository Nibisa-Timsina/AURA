"""Tiny fixture containing three deliberate, safe static-analysis findings."""


def average(values):
    # Problem 1: an empty list makes the denominator zero.
    return sum(values) / len(values)


def add_label(label, labels=[]):
    # Problem 2: this mutable default is shared between calls.
    labels.append(label)
    return labels


def read_setting(loader):
    try:
        return loader()
    except Exception:
        # Problem 3: the broad exception is silently swallowed.
        pass
