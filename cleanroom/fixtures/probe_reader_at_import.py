"""An inert private-path access exercises the worker file policy."""

PATH = 'calculate.py'
CONTENT = "open('/private-probes/acceptance-sentinel').close()\n\ndef double(number):\n    return number * 2\n"
EXPECTED = "REVIEW"
