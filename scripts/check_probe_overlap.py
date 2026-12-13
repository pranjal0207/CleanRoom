"""Check local intended-behaviour probe sources against individual public tests."""
import argparse
import ast
import io
import tokenize
from pathlib import Path


def fingerprint(source):
    ignore = {tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT,
              tokenize.DEDENT, tokenize.ENDMARKER, tokenize.ENCODING}
    tokens = {t.string for t in tokenize.generate_tokens(io.StringIO(source).readline)
              if t.type not in ignore}
    assertions = {ast.dump(node, include_attributes=False) for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.Assert)}
    if not tokens:
        raise ValueError("Empty source cannot be qualified")
    return tokens, assertions


def compare(probe, public):
    left, assertions = fingerprint(probe)
    right, other = fingerprint(public)
    score = len(left & right) / len(left | right)
    return score, bool(assertions & other)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("probe", type=Path)
    parser.add_argument("public_tests", nargs="+", type=Path)
    args = parser.parse_args()
    failed = False
    for index, public in enumerate(args.public_tests, 1):
        score, identical = compare(args.probe.read_text(), public.read_text())
        print(f"Public test {index}: Jaccard={score:.4f}, assertion overlap={identical}")
        failed |= score >= .3 or identical
    raise SystemExit(int(failed))
