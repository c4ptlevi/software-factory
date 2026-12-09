# Task

Our URL shortener (`shortener.py`) is being abused by scripts. Add a per-client rate limit to `Shortener.shorten`:
each client may create at most `limit` short links per 60-second window (limit is configurable, default 10). Calls
over the limit must fail loudly. `resolve` is not rate limited. Existing behaviour must keep working, and short codes
must stay unique.
