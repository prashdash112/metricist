from importlib.metadata import version

import metricist


def test_version_matches_package_metadata() -> None:
    assert metricist.__version__ == version("metricist")
