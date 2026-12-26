def add_item(counts, name):
    counts[name] = counts.get(name, 0) + 1
    return counts


def total_units(counts):
    return sum(counts.values())
