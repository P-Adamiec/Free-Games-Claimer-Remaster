"""Reading settings from .env, typed helpers and the list-style options."""

import importlib

import pytest

import src.core.config as config_module


@pytest.fixture(autouse=True, scope="module")
def _restore_config():
    """Reloading the module replaces the shared cfg, put a clean one back afterwards."""
    yield
    importlib.reload(config_module)


def _reload(monkeypatch, **env):
    """Reload the config module with a controlled environment.

    The developer's own .env must not leak in, or these tests would pass or fail
    depending on whose machine they run on.
    """
    # Patch the source module: reloading config re-imports load_dotenv from it.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: False)
    # Importing config once already loaded the developer's .env into the environment, so every
    # setting it knows about is cleared here. A named list would go stale and let secrets through.
    for key in set(config_module.env_setting_kinds()) | set(config_module._DEPRECATED):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(config_module).cfg


class TestBoolParsing:
    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "Yes"])
    def test_truthy(self, monkeypatch, value):
        assert _reload(monkeypatch, DRYRUN=value).dryrun is True

    @pytest.mark.parametrize("value", ["0", "false", "no", "", "maybe"])
    def test_falsy(self, monkeypatch, value):
        assert _reload(monkeypatch, DRYRUN=value).dryrun is False

    def test_default_when_unset(self, monkeypatch):
        assert _reload(monkeypatch).dryrun is False


class TestIntParsing:
    def test_reads_number(self, monkeypatch):
        assert _reload(monkeypatch, WIDTH="1920").width == 1920

    def test_falls_back_on_junk(self, monkeypatch):
        assert _reload(monkeypatch, WIDTH="wide").width == 1280


class TestNotifyToggles:
    def test_failures_are_reported_by_default_owned_games_are_not(self, monkeypatch):
        cfg = _reload(monkeypatch)
        assert cfg.notify_claim_fails is True
        assert cfg.notify_already_claimed is False

    def test_each_can_be_flipped(self, monkeypatch):
        cfg = _reload(monkeypatch, NOTIFY_CLAIM_FAILS="false", NOTIFY_ALREADY_CLAIMED="true")
        assert cfg.notify_claim_fails is False
        assert cfg.notify_already_claimed is True


class TestDebugFlags:
    def test_debug_defaults_on_libs_defaults_off(self, monkeypatch):
        cfg = _reload(monkeypatch)
        assert cfg.debug is True
        assert cfg.debug_libs is False

    def test_debug_can_be_turned_off(self, monkeypatch):
        assert _reload(monkeypatch, DEBUG="false").debug is False

    def test_library_internals_are_independent_of_debug(self, monkeypatch):
        # DEBUG alone must not switch on the CDP/HTTP/SQL firehose.
        assert _reload(monkeypatch, DEBUG="true").debug_libs is False
        assert _reload(monkeypatch, DEBUG_LIBS="true").debug_libs is True


class TestSkipStores:
    def test_aliases_resolve_to_canonical_names(self, monkeypatch):
        cfg = _reload(monkeypatch, NOTIFY_SKIP_STORES="ae, amazon ,gp")
        assert cfg.notify_skip_stores == {"aliexpress", "prime", "gamerpower"}

    def test_silences_only_listed_stores(self, monkeypatch):
        cfg = _reload(monkeypatch, NOTIFY_SKIP_STORES="aliexpress")
        assert cfg.store_notify_enabled("epic") is True
        assert cfg.store_notify_enabled("aliexpress") is False

    def test_empty_means_nothing_silenced(self, monkeypatch):
        assert _reload(monkeypatch).notify_skip_stores == set()


class TestEpicMobilePlatforms:
    def test_defaults_to_both(self, monkeypatch):
        cfg = _reload(monkeypatch)
        assert cfg.eg_mobile is True
        assert cfg.eg_mobile_platform_list == ["android", "ios"]

    def test_respects_a_single_platform(self, monkeypatch):
        cfg = _reload(monkeypatch, EG_MOBILE_PLATFORMS="android")
        assert cfg.eg_mobile_platform_list == ["android"]

    def test_tolerates_spacing_and_case(self, monkeypatch):
        cfg = _reload(monkeypatch, EG_MOBILE_PLATFORMS=" IOS , Android ")
        assert cfg.eg_mobile_platform_list == ["ios", "android"]

    def test_drops_unknown_values(self, monkeypatch):
        cfg = _reload(monkeypatch, EG_MOBILE_PLATFORMS="android,windows")
        assert cfg.eg_mobile_platform_list == ["android"]

    def test_can_be_disabled(self, monkeypatch):
        assert _reload(monkeypatch, EG_MOBILE="false").eg_mobile is False


class TestVncUrl:
    """The one-click link in every "manual action needed" notification.

    VNC_URL is for reverse proxies (issue #3): it must win over VNC_IP and
    NOVNC_PORT, while leaving those two working exactly as before for everyone else.
    """

    def test_default_is_unchanged(self, monkeypatch):
        assert _reload(monkeypatch).vnc_url == "http://localhost:7080/?autoconnect=true"

    def test_host_and_port_still_work_together(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_IP="192.168.1.100", NOVNC_PORT="8080")
        assert cfg.vnc_url == "http://192.168.1.100:8080/?autoconnect=true"

    def test_full_url_drops_the_port(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="https://fgc.reverseproxy.tld")
        assert cfg.vnc_url == "https://fgc.reverseproxy.tld/?autoconnect=true"

    def test_full_url_overrides_host_and_port(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="https://fgc.reverseproxy.tld",
                      VNC_IP="192.168.1.100", NOVNC_PORT="8080")
        assert cfg.vnc_url == "https://fgc.reverseproxy.tld/?autoconnect=true"

    def test_trailing_slash_does_not_double_up(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="https://fgc.reverseproxy.tld/")
        assert cfg.vnc_url == "https://fgc.reverseproxy.tld/?autoconnect=true"

    def test_a_path_is_kept(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="https://proxy.tld/fgc")
        assert cfg.vnc_url == "https://proxy.tld/fgc/?autoconnect=true"

    def test_missing_scheme_becomes_https(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="fgc.reverseproxy.tld")
        assert cfg.vnc_url == "https://fgc.reverseproxy.tld/?autoconnect=true"

    def test_plain_http_is_honoured(self, monkeypatch):
        cfg = _reload(monkeypatch, VNC_URL="http://nas.local:9000")
        assert cfg.vnc_url == "http://nas.local:9000/?autoconnect=true"

    @pytest.mark.parametrize("value", ["", "   ", "/"])
    def test_empty_value_falls_back_to_host_and_port(self, monkeypatch, value):
        cfg = _reload(monkeypatch, VNC_URL=value, VNC_IP="192.168.1.100")
        assert cfg.vnc_url == "http://192.168.1.100:7080/?autoconnect=true"


class TestAliExpressPageRetries:
    """The second chance for a coin page that loads but paints nothing."""

    def test_defaults_to_several_extra_approaches(self, monkeypatch):
        # One usable page in eight looks was measured, so a single retry is not enough.
        assert _reload(monkeypatch).ae_page_retries == 4

    def test_zero_gives_up_on_the_first_look(self, monkeypatch):
        assert _reload(monkeypatch, AE_PAGE_RETRIES="0").ae_page_retries == 0

    def test_junk_falls_back_to_the_default(self, monkeypatch):
        assert _reload(monkeypatch, AE_PAGE_RETRIES="soon").ae_page_retries == 4

    def test_a_negative_value_cannot_ask_for_negative_attempts(self, monkeypatch):
        # The loop clamps with max(0, ...), so this must never run a single approach.
        assert max(0, _reload(monkeypatch, AE_PAGE_RETRIES="-3").ae_page_retries) == 0



class TestItchioRecoveryCodes:
    """Recovery codes are a comma-separated list, and the list itself is the switch."""

    def test_no_codes_by_default(self, monkeypatch):
        assert _reload(monkeypatch).itchio_otp_codes == []

    def test_codes_are_split_and_trimmed(self, monkeypatch):
        cfg = _reload(monkeypatch, ITCHIO_OTP_CODES=" 12345678 , 23456789,34567890 ")
        assert cfg.itchio_otp_codes == ["12345678", "23456789", "34567890"]

    def test_blank_entries_are_dropped(self, monkeypatch):
        codes = _reload(monkeypatch, ITCHIO_OTP_CODES="12345678,,  ,23456789").itchio_otp_codes
        assert codes == ["12345678", "23456789"]

    def test_no_second_setting_is_needed(self, monkeypatch):
        # Pasting codes in used to do nothing until a switch nobody knew about was found.
        assert not hasattr(_reload(monkeypatch), "itchio_otp_enable")


class TestAuthenticatorSecrets:
    """Every store spells it the same way now, and the old spelling still works."""

    NEW = {"EG_OTP_KEY": "eg_otp_key", "PG_OTP_KEY": "pg_otp_key", "GOG_OTP_KEY": "gog_otp_key",
           "UBI_OTP_KEY": "ubi_otp_key", "ITCHIO_OTP_KEY": "itchio_otp_key",
           "FANATICAL_OTP_KEY": "fanatical_otp_key"}

    @pytest.mark.parametrize("name,field", sorted(NEW.items()))
    def test_the_new_name_is_read(self, monkeypatch, name, field):
        assert getattr(_reload(monkeypatch, **{name: "ABCDEFGH"}), field) == "ABCDEFGH"

    @pytest.mark.parametrize("name,field", sorted(NEW.items()))
    def test_your_own_env_cannot_reach_these_tests(self, monkeypatch, name, field):
        # A failing assert prints the value it compared, and these values are live secrets.
        assert getattr(_reload(monkeypatch), field) is None

    # Only these three ever shipped under the old spelling: EG and PG since 1.0, UBI since 1.6.
    @pytest.mark.parametrize("name,field", [("EG_OTPKEY", "eg_otp_key"), ("PG_OTPKEY", "pg_otp_key"),
                                            ("UBI_OTPKEY", "ubi_otp_key")])
    def test_the_old_name_still_works(self, monkeypatch, name, field):
        assert getattr(_reload(monkeypatch, **{name: "ABCDEFGH"}), field) == "ABCDEFGH"

    @pytest.mark.parametrize("name", ["GOG_OTPKEY", "ITCHIO_OTPKEY"])
    def test_a_name_that_never_shipped_carries_no_shim(self, monkeypatch, name):
        from src.core import config as config_module
        assert name not in config_module._DEPRECATED

    def test_the_new_name_wins(self, monkeypatch):
        assert _reload(monkeypatch, EG_OTP_KEY="ABCDEFGH", EG_OTPKEY="HGFEDCBA").eg_otp_key == "ABCDEFGH"

    @pytest.mark.parametrize("pasted", ["JBSW Y3DP EHPK 3PXP", "jbswy3dpehpk3pxp", "JBSWY3DPEHPK3PXP=", "JBSWY3DPEHPK3PXP======"])
    def test_a_key_as_sites_show_it_is_read(self, monkeypatch, pasted):
        assert _reload(monkeypatch, EG_OTP_KEY=pasted).eg_otp_key == "JBSWY3DPEHPK3PXP"

    # Issue #88: a letter too many or too few crashed the whole Epic sign-in with "Incorrect padding".
    @pytest.mark.parametrize("broken", ["JBSWY3DPEHPK3PXPJ", "ABCDEF", "123456", "otpauth://totp/x?secret=JBSWY3DP"])
    def test_a_key_that_cannot_be_one_counts_as_not_set(self, monkeypatch, broken):
        assert _reload(monkeypatch, EG_OTP_KEY=broken).eg_otp_key is None

    def test_a_broken_key_is_named_at_startup_without_its_value(self, monkeypatch):
        from src.core import config as config_module
        monkeypatch.setenv("EG_OTP_KEY", "JBSWY3DPEHPK3PXPJ")
        monkeypatch.setenv("GOG_OTP_KEY", "JBSWY3DPEHPK3PXP")
        warnings = [line for line in config_module.settings_warnings() if "OTP" in line]
        assert len(warnings) == 1 and warnings[0].startswith("EG_OTP_KEY is not the key")
        assert "JBSW" not in warnings[0]

    def test_the_old_name_is_named_in_the_warning(self, monkeypatch, tmp_path):
        from src.core import config as config_module
        monkeypatch.setattr(config_module, "_env_root", tmp_path / ".env")
        monkeypatch.setattr(config_module, "_env_data", tmp_path / "config.env")
        (tmp_path / ".env").write_text("EG_OTPKEY=secret\n", encoding="utf-8")
        warnings = config_module.settings_warnings()
        assert any("EG_OTPKEY" in line and "EG_OTP_KEY" in line for line in warnings)
        assert not any("secret" in line for line in warnings)


class TestQuotedValues:
    """A password written as 'secret' in .env arrives with its quotes through docker run or a NAS form."""

    @pytest.mark.parametrize("raw,expected", [
        ("'my pass'", "my pass"),
        ('"my pass"', "my pass"),
        ("my pass", "my pass"),
        ("it's", "it's"),
        ("'", "'"),
        ("'mixed\"", "'mixed\""),
        ("''", ""),
    ])
    def test_one_matching_pair_is_taken_off(self, raw, expected):
        assert config_module.unquote(raw) == expected

    def test_a_quoted_password_reaches_the_store_without_quotes(self, monkeypatch):
        cfg = _reload(monkeypatch, INDIEGALA_PASSWORD="'my pass'", INDIEGALA_EMAIL='"me@example.com"')
        assert cfg.indiegala_password == "my pass"
        assert cfg.indiegala_email == "me@example.com"

    def test_a_variable_the_bot_does_not_know_keeps_its_quotes(self, monkeypatch):
        monkeypatch.setenv("SOMETHING_ELSE", "'kept'")
        _reload(monkeypatch)
        import os
        assert os.environ["SOMETHING_ELSE"] == "'kept'"


class TestEpicCaptchaAsk:
    def test_off_by_default_so_a_puzzle_waits_for_the_next_run(self, monkeypatch):
        assert _reload(monkeypatch).eg_captcha_ask is False

    def test_on_asks_you_over_vnc(self, monkeypatch):
        assert _reload(monkeypatch, EG_CAPTCHA_ASK="true").eg_captcha_ask is True
        assert _reload(monkeypatch).eg_captcha_close is False
        assert _reload(monkeypatch, EG_CAPTCHA_CLOSE="true").eg_captcha_close is True



class TestSettingsFromFiles:
    """`<NAME>_FILE` points at a Docker secret instead of keeping the password in .env (#115)."""

    def _file(self, tmp_path, text, name="secret"):
        path = tmp_path / name
        path.write_bytes(text.encode("utf-8"))
        return str(path)

    def test_a_password_file_fills_the_setting(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, EG_PASSWORD="", EG_PASSWORD_FILE=self._file(tmp_path, "my pass  \r\n"))
        assert cfg.eg_password == "my pass  "
        assert not config_module._file_problems

    def test_an_authenticator_key_from_a_file_is_read_like_one_from_env(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, EG_OTP_KEY="", EG_OTP_KEY_FILE=self._file(tmp_path, "jbsw y3dp ehpk 3pxp\n"))
        assert cfg.eg_otp_key == "JBSWY3DPEHPK3PXP"

    def test_a_quoted_path_from_docker_run_still_opens(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, EG_PASSWORD="", EG_PASSWORD_FILE=f"'{self._file(tmp_path, 'pw')}'")
        assert cfg.eg_password == "pw"

    def test_the_setting_itself_wins_and_both_are_named_without_values(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, EG_PASSWORD="from-env", EG_PASSWORD_FILE=self._file(tmp_path, "from-file"))
        assert cfg.eg_password == "from-env"
        warning = [line for line in config_module.settings_warnings() if "EG_PASSWORD_FILE" in line]
        assert len(warning) == 1 and "Both" in warning[0]
        assert "from-env" not in warning[0] and "from-file" not in warning[0]

    def test_the_same_value_in_both_is_no_conflict(self, monkeypatch, tmp_path):
        _reload(monkeypatch, EG_PASSWORD="same", EG_PASSWORD_FILE=self._file(tmp_path, "same\n"))
        assert not config_module._file_problems

    def test_a_missing_file_leaves_the_setting_empty_and_says_so(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, EG_PASSWORD="", EG_PASSWORD_FILE=str(tmp_path / "nope"))
        assert not cfg.eg_password
        warning = [line for line in config_module.settings_warnings() if "EG_PASSWORD_FILE" in line]
        assert len(warning) == 1 and "cannot read (FileNotFoundError)" in warning[0]
        assert str(tmp_path) not in warning[0]

    def test_a_file_name_in_env_is_a_known_setting(self, monkeypatch, tmp_path):
        _reload(monkeypatch, EG_PASSWORD="", EG_PASSWORD_FILE=self._file(tmp_path, "pw"))
        monkeypatch.setattr(config_module, "_env_root", tmp_path / ".env")
        monkeypatch.setattr(config_module, "_env_data", tmp_path / "config.env")
        (tmp_path / ".env").write_text(f"EG_PASSWORD_FILE={tmp_path / 'secret'}\nNOPE_FILE=/x\n", encoding="utf-8")
        warnings = config_module.settings_warnings()
        assert not any(line.startswith("EG_PASSWORD_FILE") for line in warnings)
        assert any(line.startswith("NOPE_FILE is not a setting") for line in warnings)

    @pytest.mark.parametrize("text", ["", "\n", "\r\n"])
    def test_an_empty_file_is_not_taken_and_says_so(self, monkeypatch, tmp_path, text):
        cfg = _reload(monkeypatch, VNC_PASSWORD="", VNC_PASSWORD_FILE=self._file(tmp_path, text))
        assert cfg.vnc_password_set is False
        assert any("VNC_PASSWORD_FILE points to an empty file" in line for line in config_module.settings_warnings())

    def test_a_setting_docker_reads_first_cannot_come_from_a_file(self, monkeypatch, tmp_path):
        _reload(monkeypatch, PUID="", PUID_FILE=self._file(tmp_path, "1000"))
        import os
        assert not os.environ.get("PUID")
        assert any(line.startswith("PUID_FILE does nothing") for line in config_module.settings_warnings())

    def test_the_vnc_password_from_a_file_counts_as_set(self, monkeypatch, tmp_path):
        cfg = _reload(monkeypatch, VNC_PASSWORD="", VNC_PASSWORD_FILE=self._file(tmp_path, "vnc"))
        assert cfg.vnc_password_set is True


class TestRepeatedFailsHours:
    @pytest.mark.parametrize("raw,expected", [("", 0), ("24", 24), ("168", 168), ("-5", 0), ("day", 0)])
    def test_hours_or_every_run(self, monkeypatch, raw, expected):
        assert _reload(monkeypatch, NOTIFY_REPEATED_FAILS_HOURS=raw).notify_repeated_fails_hours == expected
