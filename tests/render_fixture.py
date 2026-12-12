#!/usr/bin/env python3
"""Print all optional resources for CI schema validation; never apply this fixture."""
import json
from test_local_server import all_apps, local

print(json.dumps(local.render(local.validate(all_apps())), indent=2))
