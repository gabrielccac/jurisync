from tools.test_changed import suites


def test_connector_changes_include_contracts_and_avoid_duplicate_test_files():
    assert suites({"src/jurisync/connectors/stj/server.py", "tests/connectors/stj/test_stj.py"}) == [
        "tests/connectors/stj",
        "tests/core/test_response_contracts.py",
        "tests/hosted/test_contract_snapshots.py",
    ]


def test_shared_edits_and_fixtures_fall_back_to_the_full_suite():
    assert suites({"docs/performance.md"}) == []
    assert suites({"src/jurisync/hosted/cli.py"}) == ["tests/hosted"]
    assert suites({"tests/conftest.py"}) == ["tests"]
    assert suites({"src/jurisync/core/service.py"}) == ["tests"]
    assert suites({"src/jurisync/connectors/fictional/server.py"}) == ["tests"]
