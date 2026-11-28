import copy
import json
import pathlib

import jsonschema
import pytest
import yaml

ROOT = pathlib.Path(__file__).parent.parent
SCHEMA = json.loads((ROOT / "spec/harness.schema.json").read_text())
EXAMPLE = yaml.safe_load((ROOT / "spec/example.yaml").read_text())


def errors(spec):
    return list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(spec))


def mutated(fn):
    spec = copy.deepcopy(EXAMPLE)
    fn(spec)
    return spec


def test_example_valid():
    assert errors(EXAMPLE) == []


def test_bundled_schema_matches_spec_schema():
    bundled = json.loads((ROOT / "src/hafs/harness.schema.json").read_text())
    assert bundled == SCHEMA


def test_paid_prod_requires_budget_caps():
    assert errors(mutated(lambda s: s["limits"].pop("budget_usd_per_day")))


def test_local_prod_needs_no_budget():
    def f(s):
        s["models"]["prod"] = {"provider": "hafs-qwen"}
        s["limits"].pop("budget_usd_per_run")
        s["limits"].pop("budget_usd_per_day")

    assert errors(mutated(f)) == []


@pytest.mark.parametrize(
    "fn",
    [
        lambda s: s["models"]["prod"].update(api_key="sk-inline"),  # key inline ditolak
        lambda s: s["models"]["prod"].update(key_ref="sk-inline"),  # bukan secret://
        lambda s: s["models"].pop("dev"),
        lambda s: s["limits"].update(max_steps=0),
        lambda s: s.update(name="Bad Name"),
        lambda s: s.update(unknown_field=1),
    ],
)
def test_invalid_rejected(fn):
    assert errors(mutated(fn))
