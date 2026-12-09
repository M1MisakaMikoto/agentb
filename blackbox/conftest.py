from __future__ import annotations

import pytest

from agentb_blackbox import AgentBClient, BlackBoxConfig, RunState


def pytest_configure(config):
    config.addinivalue_line("markers", "p0: production release-blocking case")
    config.addinivalue_line("markers", "full: longer production-equivalence case")


@pytest.fixture(scope="session")
def blackbox_config() -> BlackBoxConfig:
    return BlackBoxConfig.from_env()


@pytest.fixture(scope="session")
def run_state(blackbox_config: BlackBoxConfig, request) -> RunState:
    state = RunState(blackbox_config)
    request.config._blackbox_run_state = state
    yield state
    state.finish()


@pytest.fixture
def case_dir(request, run_state: RunState):
    return run_state.case_dir(request.node.nodeid)


@pytest.fixture
def api(blackbox_config: BlackBoxConfig, run_state: RunState, case_dir):
    client = AgentBClient(blackbox_config, run_state, case_dir)
    yield client
    client.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    run_state = getattr(item.config, "_blackbox_run_state", None)
    if run_state is not None:
        run_state.record_report(item, report)
