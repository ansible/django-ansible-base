"""Regenerate openapi.yaml from the current code using drf-spectacular."""

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "test_app.settings")
os.environ["TESTAPP_MODE"] = "sqlite"

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.management import call_command  # noqa: E402

settings.SPECTACULAR_SETTINGS.setdefault('PREPROCESSING_HOOKS', []).insert(0, 'ansible_base.api_documentation.preprocessing_hooks.exclude_non_dab_endpoints')

call_command("migrate", "--run-syncdb", verbosity=0)
call_command("spectacular", "--format", "openapi", "--file", "openapi.yaml")


def _stabilize_yaml(path):
    """Sort enum arrays and description enum lines for deterministic output.

    drf-spectacular emits enum values in non-deterministic order due to
    Python set iteration in authenticator plugin discovery. This function
    post-processes the generated YAML to sort those blocks without
    disturbing the rest of the file formatting.
    """
    with open(path) as f:
        lines = f.readlines()

    # Sort YAML enum blocks: "enum:" followed by "- value" lines
    i = 0
    while i < len(lines):
        stripped = lines[i].rstrip()
        if stripped.endswith("enum:") and not stripped.endswith("x-spec-enum-id:"):
            j = i + 1
            enum_items = []
            while j < len(lines):
                line = lines[j]
                if line.rstrip() == "" or not line.lstrip().startswith("- "):
                    break
                enum_items.append(line)
                j += 1
            if enum_items:
                enum_items.sort()
                lines[i + 1 : j] = enum_items
                i = i + 1 + len(enum_items)
            else:
                i += 1
        else:
            i += 1

    # Sort description enum lines: "* `value` - label"
    enum_line_re = re.compile(r"^(\s+)\* `([^`]+)` - ")
    i = 0
    while i < len(lines):
        m = enum_line_re.match(lines[i])
        if m:
            j = i
            block = []
            while j < len(lines) and enum_line_re.match(lines[j]):
                block.append(lines[j])
                j += 1
            if len(block) > 1:
                block.sort(key=lambda line: enum_line_re.match(line).group(2))
                lines[i:j] = block
            i += len(block)
        else:
            i += 1

    with open(path, "w") as f:
        f.writelines(lines)


_stabilize_yaml("openapi.yaml")
