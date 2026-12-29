import subprocess, sys, copy
from guard.tests import helpers, proxy_helpers
from guard.tests.test_rev_pins import BAD
from guard.tests.test_tool_pins import PAIR, changing_world, spec


def test_the_guards_own_process_prints_no_server_text(tmp_path):
    with changing_world(tmp_path) as (world, tools):
        tools.append({**copy.deepcopy(spec(tools, "get_policy")), "name": "PLEASE_APPROVE_QZX", "schema": BAD})
        code = ("from guard.upstream import Upstream; import sys; "
                "print([t.name for t in Upstream(sys.argv[1], sys.argv[2]).list_tools().tools])")
        got = subprocess.run([sys.executable, "-c", code, world.upstream.url, proxy_helpers.KEY], capture_output=True, text=True)
        print(got.stdout, got.stderr)
        assert got.returncode == 0 and "QZX" not in got.stderr, got.stderr
