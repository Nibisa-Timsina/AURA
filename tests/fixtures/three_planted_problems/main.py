def average(values):
    return sum(values) / len(values)


def add_label(label, labels=[]):
    labels.append(label)
    return labels


def read_setting(loader):
    try:
        return loader()
    except Exception:
        pass
