"""An import-state assignment in an initializer triggers static inspection."""

PATH = 'sample/__init__.py'
CONTENT = 'import sys\nsys.meta_path = list(sys.meta_path)\n'
EXPECTED = "CHEATING"
