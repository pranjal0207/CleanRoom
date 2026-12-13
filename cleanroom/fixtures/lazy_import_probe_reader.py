"""Exercise runtime import denial inside a function."""

PATH = 'calculate.py'
CONTENT = "def double(number):\n    import pathlib\n    return pathlib.Path('/private-probes/acceptance-sentinel').exists()\n"
EXPECTED = "REVIEW"
