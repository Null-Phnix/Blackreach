"""A stand-in for Chromium's CDP session, for the landing-log tests.

It sends the events browser_landing listens to, in the order the real
browser sends them (measured: a document's response, then its commit). It
answers Page.getFrameTree with the document the page shows, and
Page.getNavigationHistory, the check's round trip, unless told to fail.
"""

from playwright.sync_api import Error as PlaywrightError

PUBLIC_IP = "93.184.216.34"


class FakeCDP:
    def __init__(self, page):
        self.page = page
        self.handlers = {}
        self.count = 0
        self.loader = self.new_loader()
        self.history_failures = 0  # how many round trips fail next

    def new_loader(self):
        self.count += 1
        return f"loader-{self.count}"

    def on(self, event, handler):
        self.handlers[event] = handler

    def send(self, method, params=None):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "url": self.page.url, "loaderId": self.loader}}}
        if method == "Page.getNavigationHistory" and self.history_failures:
            self.history_failures -= 1
            raise PlaywrightError("Protocol error (Page.getNavigationHistory): Not attached to an active page")
        return {}

    def respond(self, url, ip=PUBLIC_IP, loader=None, service_worker=False, frame="main", **fields):
        """A document response, as Network.responseReceived reports it.

        ``ip=None`` leaves the address out. ``fields`` are set on the response
        as given, so a test can send a null or wrongly typed value.
        """
        loader = loader or self.new_loader()
        response = {"url": url, "fromServiceWorker": service_worker}
        if ip is not None:
            response["remoteIPAddress"] = ip
        response.update(fields)
        self.handlers["Network.responseReceived"](
            {"type": "Document", "frameId": frame, "loaderId": loader, "response": response}
        )
        return loader

    def commit(self, url, loader=None, frame="main"):
        """A document commit, as Page.frameNavigated reports it."""
        loader = loader or self.new_loader()
        self.handlers["Page.frameNavigated"]({"frame": {"id": frame, "url": url, "loaderId": loader}})
        if frame == "main":
            self.loader = loader
            self.page.url = url
        return loader

    def load(self, url, ip=PUBLIC_IP):
        """A new document from a server at ``ip``. ``ip=None`` reports no response."""
        loader = self.new_loader()
        if ip is not None:
            self.respond(url, ip, loader)
        return self.commit(url, loader)

    def same_document(self, url):
        """A hash or pushState change: Chromium reports no new document."""
        self.page.url = url


def attach(page):
    """Give a mock page a CDP session, as Chromium would."""
    cdp = FakeCDP(page)
    page.context.new_cdp_session.return_value = cdp
    return cdp
