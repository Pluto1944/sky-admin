import pytest

from config.loader import ConfigLoadError, load_settings


def test_load_settings_rejects_invalid_legend_attack_warning_ratio(tmp_path):
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        """
app: {}
account: {}
league: {}
coc_sync: {}
cwl_registration:
  legend_attack_warning_ratio: 1.1
  teams: []
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigLoadError, match="legend_attack_warning_ratio"):
        load_settings(settings)
