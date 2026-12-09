import itertools
import string

ALPHABET = string.digits + string.ascii_letters


def encode(n):
    if n == 0:
        return ALPHABET[0]
    out = []
    while n:
        n, r = divmod(n, len(ALPHABET))
        out.append(ALPHABET[r])
    return "".join(reversed(out))


class Shortener:
    def __init__(self):
        self._urls = {}
        self._counter = itertools.count(1)

    def shorten(self, url):
        code = encode(next(self._counter))
        self._urls[code] = url
        return code

    def resolve(self, code):
        return self._urls.get(code)
