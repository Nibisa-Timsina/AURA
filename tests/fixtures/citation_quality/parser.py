def parse_pairs(text):
    pairs = {}
    for entry in text.split(","):
        key, value = entry.split("=")
        pairs[key.strip()] = value.strip()
    return pairs
