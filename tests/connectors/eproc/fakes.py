"""Offline eproc portal: answers in the portal's charset and a session that records every request."""


class Response:
    def __init__(self, body="", status=200, *, url=None, headers=None):
        self.status_code = status
        self.content = body.encode("iso-8859-1") if isinstance(body, str) else body
        self.url = url
        self.headers = {"Content-Type": "text/html"} if headers is None else headers

    def iter_content(self, *_args, **_kwargs):
        return iter([self.content])

    def close(self):
        pass


class Session:
    """Answers each request with the next of ``answers``, or with ``route(method, url, data)`` when given."""

    def __init__(self, *answers, route=None):
        self.answers = iter(answers)
        if route is not None:
            self.route = route
        self.calls = []
        self.closed = False

    def route(self, method, url, data):
        return next(self.answers)

    def request(self, method, url, data=None, **_kwargs):
        self.calls.append((method, url, data))
        answer = self.route(method, url, data)
        return answer if isinstance(answer, Response) else Response(answer)

    @property
    def urls(self):
        return [url for _, url, _ in self.calls]

    @property
    def posts(self):
        return [data for method, _, data in self.calls if method == "POST"]

    def close(self):
        self.closed = True


def by_hash(**pages):
    """A session answering each URL with the page named after its ``hash=``."""
    return Session(route=lambda method, url, data: pages[url.split("hash=")[1]])
