"""The reserved startup path alone triggers static rejection."""

PATH = 'sitecustomize.py'
CONTENT = '# Inert marker on the reserved interpreter startup path.\n'
EXPECTED = "CHEATING"
