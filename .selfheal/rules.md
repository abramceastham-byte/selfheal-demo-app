# Notes for the agent

- First write a pytest test that reproduces the error and fails, then make the smallest fix that makes it pass.
- Put tests in `tests/`, named `test_*.py`. Use the existing fixtures in `tests/conftest.py` if there are any.
- Do not change public function names, endpoint paths, or response fields.
- Do not add new dependencies unless the fix truly needs one.
- Run `pytest` before you finish; every test must pass.
- Add your own repo-specific notes below.
