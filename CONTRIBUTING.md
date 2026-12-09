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

## Conduct and security

Participation is covered by the [Code of Conduct](CODE_OF_CONDUCT.md).
Report security problems as described in [SECURITY.md](SECURITY.md), not
in public issues.
