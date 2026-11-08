"""Host-aware reference helpers in feature_utils."""

import pytest

from splent_cli.services import remote
from splent_cli.utils.feature_utils import (
    namespace_spellings,
    split_ref,
    with_host,
)


class TestSplitRef:
    def test_a_short_reference_has_no_host(self):
        assert split_ref("splent-io/splent_feature_auth@v1.0.0") == (
            None,
            "splent-io/splent_feature_auth@v1.0.0",
        )

    def test_a_host_comes_off_the_front(self):
        assert split_ref("gitlab.com/acme/splent_feature_billing@v1.0.0") == (
            "gitlab.com",
            "acme/splent_feature_billing@v1.0.0",
        )

    def test_a_bare_name_is_kept(self):
        assert split_ref("splent_feature_auth") == (None, "splent_feature_auth")

    def test_note_remembers_the_host_for_that_feature(self):
        split_ref("gitlab.com/acme/splent_feature_billing", note=True)
        assert remote.lookup("acme", "splent_feature_billing").host == "gitlab.com"

    def test_without_note_nothing_is_remembered(self):
        split_ref("gitlab.com/acme/splent_feature_billing")
        assert remote.lookup("acme", "splent_feature_billing").host != "gitlab.com"

    def test_a_malformed_reference_is_refused(self):
        with pytest.raises(remote.BadReference):
            split_ref("gitlab.com/acme/splent_feature_billing/extra")


class TestWithHost:
    def test_no_host_leaves_the_reference_as_is(self):
        assert with_host(None, "acme/splent_feature_x@v1.0.0") == (
            "acme/splent_feature_x@v1.0.0"
        )

    def test_a_host_goes_in_front(self):
        assert with_host("gitlab.com", "acme/splent_feature_x") == (
            "gitlab.com/acme/splent_feature_x"
        )

    def test_it_undoes_split_ref(self):
        ref = "git.lab.example/lab/splent_feature_x@v0.1.0"
        assert with_host(*split_ref(ref)) == ref


class TestNamespaceSpellings:
    def test_the_written_spelling_comes_first(self):
        spellings = namespace_spellings("splent_io")
        assert spellings[0] == "splent_io"
        assert "splent-io" in spellings

    def test_a_namespace_without_underscores_has_one_spelling(self):
        assert namespace_spellings("acme") == ["acme"]
