def average(scores):
    return sum(scores) / len(scores)


def highest(scores):
    if not scores:
        return None
    return max(scores)
