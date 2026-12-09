def clamp(lo, hi, x):
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
