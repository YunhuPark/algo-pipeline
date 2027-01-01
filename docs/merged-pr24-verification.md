# Merged PR 24 verification

The existing Recovery CI runs only for pull requests. Its successful PR run does
not provide a run for merge commit `b8330d799e3569859b903415d712b7e251c28ca9`.

The verification workflow checks out that immutable merge commit, asserts its
identity, compiles its sources, and runs its existing regression suite. It uses
temporary databases, dummy provider keys, disabled automatic upload, and a socket
guard that rejects external connections. Tests keep their existing fake providers.
Dependency installation happens before the network guard is installed.

This verification PR changes only CI and documentation. It does not change the
application, publish content, deploy, or modify the default branch. The workflow
run belongs to this verification PR; its log proves the tested source commit.
It does not retroactively add a historical status check to the old merge commit.

Local verification at the exact merge commit: 270 tests passed with external
network connections blocked. The merge commit and the final PR 24 commit have the
same Git tree. Remote verification results are recorded separately after the run.
