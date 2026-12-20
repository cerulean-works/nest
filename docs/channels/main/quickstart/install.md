Create a project and add the development build of the Nest SDK from `main`, the
branch the Main deployment runs:

```bash
uv init --python 3.14 hello-nest
cd hello-nest
uv add "cerulean-nest @ git+https://github.com/cerulean-works/nest@main"
```

`uv.lock` now pins the commit `main` pointed to when you ran this. Run every command
below from this directory with `uv run`. `uv run nest --version` prints the SDK
version, which many commits of `main` share; the commit in `uv.lock` tells them
apart. Main is redeployed from `main` by its
operator, so the commit it runs can lag the branch or be ahead of your lock. If a
call fails after Main changes, update with `uv lock --upgrade-package cerulean-nest`, or ask
the operator for Main's deployed commit and install that exactly by replacing
`@main` with `@<commit>`. Never use this build with the Release deployment
(`nest.cerulean.works`): see
[Releases and `@main`](installation#releases-and-main).
