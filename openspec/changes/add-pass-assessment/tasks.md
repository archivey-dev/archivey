## 1. Settle the draft

- [ ] 1.1 Review the grading matrix and scope with the maintainer. Record decisions in
  design.md.
- [ ] 1.2 Run both inventory adapters without their private diagnostic sets. Record
  disagreements.
- [ ] 1.3 Prototype shared checks on gzip and solid 7z. Measure memory and extra reads.

## 2. Implement

- [ ] 2.1 Add immutable types and preserve report construction and existing pass
  implementations.
- [ ] 2.2 Classify diagnostic evidence exhaustively and reuse cached listing evidence
  once.
- [ ] 2.3 Track pass termination and scoped stream checks, including caught and shared
  failures.
- [ ] 2.4 Populate verification assessments without changing exceptions or diagnostic
  counts.
- [ ] 2.5 Document listing and backup recipes, scope, migration and the experimental
  surface.

## 3. Verify

- [ ] 3.1 Test early close, rejection while active, no reread, concurrent scopes and
  call order.
- [ ] 3.2 Test the matrix with zero retention, selection, salvage, unsupported and
  shared checks.
- [ ] 3.3 Check valid and invalid consumers with ty and Pyrefly. Re-run the inventory
  fixtures.
- [ ] 3.4 Compare time and allocations separately. Run repository gates and API surface
  review.
- [ ] 3.5 Run `openspec validate --strict add-pass-assessment`.
