# The real app with one slow lookup, served by a real uvicorn in test_shutdown.py
# (demo #279). The delay gives the test a request that is still in flight.
import time

from app.links import InMemoryLinkStore, Link
from app.main import create_app

SLOW_CODE = "slow123"
LOOKUP_SECONDS = 2.0


class SlowStore(InMemoryLinkStore):
    def get(self, code: str) -> Link | None:
        print("lookup started", flush=True)
        time.sleep(LOOKUP_SECONDS)
        return super().get(code)


store = SlowStore()
store.create(SLOW_CODE, "https://example.com/slow", created_by="test")
app = create_app(store=store)
