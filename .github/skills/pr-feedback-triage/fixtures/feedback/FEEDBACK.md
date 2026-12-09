# Review feedback, round 1

### [review_comment #101] @alice on `shortener.py` line 31
```diff
@@ -20,6 +20,14 @@ class Shortener:
+    def shorten(self, url, client="anon"):
+        if not self._limiter.allow(client, self._clock()):
+            raise RateLimited(client)
```

Is it actually guaranteed that a client can never exceed the limit inside one window, or is that just tested?

### [review_comment #102] @alice on `shortener.py` line 12
```diff
@@ -10,3 +10,5 @@
+WINDOW_SEC = 60
```

Please make the window length configurable per Shortener instance; we need 1 s windows in our load tests.

### [issue_comment #103] @bob

LGTM overall, nice proof write-up 👍

### [issue_comment #104] @carol

While you're at it, could you also add a Redis backend so this works across processes?
