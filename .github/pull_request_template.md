## Summary

- Describe the safety or functionality change.

## Verification

- `ruff check .` — result:
- `python -m pytest -q` — result:
- Windows CI — result:
- Real hardware or VM verification — result or "not run":

## Safety checklist

- [ ] Fail-closed behavior is preserved for unknown disks and identities.
- [ ] No destructive operation occurs before preflight validation.
- [ ] Tests use fakes at destructive seams; no real disk was written.
- [ ] Remaining limitations are documented.
