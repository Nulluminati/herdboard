    <type>(<scope>): <summary>

    - Type: one of `feat` (a new feature), `fix` (a bug fix), `docs` (documentation only),
      `refactor` (no change in behavior), `perf` (faster), `test` (tests only), `build` (build or
      dependencies), `ci` (continuous integration), `chore` (other upkeep).
    - Scope: optional. The part of the code that changed, in one lower case word, such as `auth`.
    - Summary: imperative mood ("add", not "added" or "adds"), lower case first word, no period.
    - The whole title is at most 72 characters.
    - A breaking change puts `!` before the colon: `feat(api)!: remove the v1 routes`.
