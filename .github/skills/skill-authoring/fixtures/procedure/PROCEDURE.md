# Procedure that worked (from a factory retrospective)

When a Python CLI must keep working on Windows and Linux, we tested it like a real user:

1. Build a wheel in a clean temp folder: `python -m pip wheel . -w dist --no-deps`.
2. Create a fresh virtual environment in a temp folder: `python -m venv .venv-usage`.
3. Install the wheel into it: `.venv-usage/Scripts/python -m pip install dist/*.whl` on Windows,
   `.venv-usage/bin/python -m pip install dist/*.whl` elsewhere.
4. Run the console script from that venv with real arguments and check exit code and output
   (e.g. `mytool --version` prints the version from pyproject.toml).
5. Pitfalls: the console script lives in `Scripts\mytool.exe` on Windows; `dist/*.whl` globbing does not work in
   cmd.exe (use Python's glob); leftover `build/` folders can leak stale files into the wheel (delete `build/` first).

Turn this into a reusable Copilot skill.
