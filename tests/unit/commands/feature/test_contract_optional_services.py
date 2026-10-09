"""A service reached only where its absence is tolerated is optional.

service_proxy returns a lazy proxy, so creating one never fails and comparing
it with None never looks the service up. Only using it does, and an absent
service raises KeyError there. A feature that uses a service only inside a
try whose handler catches that error works without the service, so the
contract lists it under requires.features_optional, not requires.features.

Regenerating editions' contract listed team as required although editions
reaches TeamService only that way; the first test is that code.
"""

from splent_cli.commands.feature.feature_release import infer_contract

SERVICES = {"TeamService": "team", "MailService": "mail"}


def _contract(tmp_path, services_py: str):
    name = "splent_feature_demo"
    src = tmp_path / name / "src" / "splent_io" / name
    src.mkdir(parents=True)
    (src / "services.py").write_text(services_py)
    return infer_contract(
        str(tmp_path / name), "splent_io", name, service_map=SERVICES, table_map={}
    )


def _requires(contract):
    return contract["requires_features"], contract["requires_features_optional"]


class TestTolerated:
    def test_editions_speakers(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def speakers(self, edition):\n"
            "    try:\n"
            '        team = service_proxy("TeamService")\n'
            "    except Exception:\n"
            "        team = None\n"
            "    seen = {}\n"
            "    for name in names:\n"
            "        member = None\n"
            "        if team is not None:\n"
            "            try:\n"
            "                member = team.find_by_name(name)\n"
            "            except Exception:\n"
            "                member = None\n"
            "        seen[name] = member\n"
            "    return seen\n",
        )
        assert _requires(contract) == ([], ["team"])

    def test_a_none_check_is_not_a_use(self, tmp_path):
        contract = _contract(
            tmp_path,
            'team = service_proxy("TeamService")\n'
            "def f():\n"
            "    if team is None:\n"
            "        return []\n"
            "    try:\n"
            "        return team.all()\n"
            "    except KeyError:\n"
            "        return []\n",
        )
        assert _requires(contract) == ([], ["team"])

    def test_lookup_error_and_tuples_tolerate_it(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except LookupError:\n"
            "        pass\n"
            "def g():\n"
            "    try:\n"
            '        service_proxy("MailService").send()\n'
            "    except (ValueError, KeyError):\n"
            "        pass\n",
        )
        assert _requires(contract) == ([], ["mail", "team"])

    def test_a_bare_except_tolerates_it(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except:\n"
            "        pass\n",
        )
        assert _requires(contract) == ([], ["team"])


class TestRequired:
    def test_a_handler_that_does_not_catch_the_lookup_error(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except ValueError:\n"
            "        pass\n",
        )
        assert _requires(contract) == (["team"], [])

    def test_try_finally_tolerates_nothing(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    finally:\n"
            "        cleanup()\n",
        )
        assert _requires(contract) == (["team"], [])

    def test_truthiness_looks_the_service_up(self, tmp_path):
        """bool() of the lazy proxy resolves it, so this raises when absent."""
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        team = service_proxy("TeamService")\n'
            "    except Exception:\n"
            "        team = None\n"
            "    if team:\n"
            "        return 1\n",
        )
        assert _requires(contract) == (["team"], [])

    def test_a_use_after_the_none_check_outside_any_try(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        team = service_proxy("TeamService")\n'
            "    except Exception:\n"
            "        team = None\n"
            "    if team is not None:\n"
            "        return team.all()\n",
        )
        assert _requires(contract) == (["team"], [])

    def test_one_hard_use_wins_over_tolerated_ones(self, tmp_path):
        contract = _contract(
            tmp_path,
            'mail = service_proxy("MailService")\n'
            "def f():\n"
            "    try:\n"
            "        mail.send()\n"
            "    except Exception:\n"
            "        pass\n"
            "def g():\n"
            "    mail.send()\n",
        )
        assert _requires(contract) == (["mail"], [])

    def test_a_handler_that_raises_again_tolerates_nothing(self, tmp_path):
        """Logging and raising again lets the absence through."""
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except Exception:\n"
            "        log()\n"
            "        raise\n"
            "def g():\n"
            "    try:\n"
            '        service_proxy("MailService").send()\n'
            "    except KeyError as e:\n"
            "        raise e\n",
        )
        assert _requires(contract) == (["mail", "team"], [])

    def test_a_handler_that_raises_something_else_tolerates_nothing(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except KeyError as e:\n"
            '        raise RuntimeError("team is required") from e\n',
        )
        assert _requires(contract) == (["team"], [])

    def test_one_tolerant_handler_among_others_is_enough(self, tmp_path):
        contract = _contract(
            tmp_path,
            "def f():\n"
            "    try:\n"
            '        service_proxy("TeamService").all()\n'
            "    except ValueError:\n"
            "        raise\n"
            "    except KeyError:\n"
            "        return []\n",
        )
        assert _requires(contract) == ([], ["team"])
