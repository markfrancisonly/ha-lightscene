#!/bin/sh
# Run the tests in a throwaway container of a Home Assistant image, with the
# official test package of the same version. Nothing outside it is touched.
# Usage: tests/run.sh [image]
set -e
cd "$(dirname "$0")/.."
tar c custom_components tests | docker run --rm -i --entrypoint sh "${1:-homeassistant/home-assistant:latest}" -c '
  set -e
  mkdir /repo && cd /repo && tar x
  version=$(python3 -c "from homeassistant.const import __version__; print(__version__)")
  echo "Home Assistant $version"
  pip install -q --root-user-action=ignore "pytest-homeassistant==$version"
  # Home Assistant must be imported before the pytest plugins import httpx.
  timeout 300 python3 -c "import sys, homeassistant, pytest; sys.exit(pytest.main(sys.argv[1:]))" \
    -q -o asyncio_mode=auto -o faulthandler_timeout=60 -p no:cacheprovider tests
'
