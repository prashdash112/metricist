# Contributing

Metricist is pre-alpha and not ready for outside code contributions yet.
Setup instructions and contribution rules will be added as the project
takes shape (see [docs/ROADMAP.md](docs/ROADMAP.md)).

Until then, issues are welcome: bug reports, questions and comments on
the roadmap.

## Development setup

You need [uv](https://docs.astral.sh/uv/) and `make`. uv installs the
pinned Python version for you.

```sh
make install                          # create backend/.venv from uv.lock
uv run --directory backend pre-commit install
make check                            # lint, format check, types, tests
```

`make fmt` formats and auto-fixes what it can. CI runs `make check` on
every pull request.

### Demo database and integration tests

The demo stack needs Docker with Compose v2. It runs Postgres on
`127.0.0.1:5433` and Prometheus on `127.0.0.1:9090`, seeded with synthetic
data described in [deploy/demo/DATA.md](deploy/demo/DATA.md).

```sh
make demo-up                          # start and seed; waits until ready
make test-integration                 # tests marked `integration`
make eval                             # golden questions, fake model
make demo-down                        # stop and delete the data
```

The integration tests and evals also run in CI. `make demo-up` starts
only the data services; `docker compose --profile demo up` also builds
and starts Metricist itself, as in the README quickstart.

## Releases

Releases are cut by tagging `vX.Y.Z` on `main` after the version in
`backend/pyproject.toml` and `CHANGELOG.md` are updated. The release
workflow checks the tag matches the version, then publishes to PyPI
(trusted publishing, `pypi` environment) and pushes the image to GHCR.

## Conduct and security

Participation is covered by the [Code of Conduct](CODE_OF_CONDUCT.md).
Report security problems as described in [SECURITY.md](SECURITY.md), not
in public issues.
