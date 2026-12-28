# Pull Request Template for FastAPI-boilerplate

## Description
Please provide a clear and concise description of what your pull request is about.

## Changes
Briefly list the changes you've made. If applicable, also link any relevant issues or pull requests.

## Tests
Describe the tests you added or modified to cover your changes, if applicable.

## Checklist
- [ ] My code follows the code style of this project.
- [ ] I have added tests that cover my changes (if applicable).
- [ ] All new and existing tests passed.
- [ ] **Every module whose code I touched has its `AGENTS.md` updated in this
      same PR** — or this PR explains why that doc is still accurate. This
      covers renaming/moving/deleting a file, changing a test path, and
      changing a public class or function name. "A module" is any directory
      with its own `AGENTS.md`; the full list is in "Documentation Ownership"
      in the root [AGENTS.md](../../AGENTS.md).
- [ ] If modifying `src/migrations/versions/`, I verified `scripts/checks/migration_safety.py`, reviewed the generated `--sql` output, and followed Expand-Contract for any destructive change.

## Additional Notes
Include any additional information that you think is important for reviewers to know.
