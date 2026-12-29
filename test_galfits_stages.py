import json
from unittest.mock import MagicMock, patch
import pytest
import main


@pytest.mark.parametrize("mode,limit,images,last", [
    ("All Stages", 8, "6", "Image-SED"),
    ("Image then SED", 8, "7", "SED"),
    ("Image Fitting", 8, "8", None),
    ("All Stages", 0, "0", "Image-SED"),
])
def test_phase_budget_and_tools(mode, limit, images, last):
    request = dict(data_type="multi_band", fitting_mode=mode, max_rounds=limit,
                   galaxy_dir="/tmp/example", lyric_file="input.lyric", instructions="")
    env = main._multiband_image_mcp_env(request)
    assert env["PLATFORM_GALFITS_IMAGE_ROUNDS"] == images
    assert env.get("PLATFORM_GALFITS_LAST_STAGE") == last
    prompt = main._build_ai_prompt("test", request)
    assert ("run_galfits_sed_fitting" in prompt) == bool(last)
    assert ("run_galfits_image_sed_fitting" in prompt) == (last == "Image-SED")


@pytest.mark.parametrize("stages,success", [
    (["Image"], False), (["Image", "SED"], False), (["Image", "Image-SED"], False),
    (["Image", "Image-SED", "SED"], False), (["Image", "Image", "SED", "Image-SED"], True),
])
def test_require_selected_phases(stages, success):
    request = dict(fitting_mode="All Stages", local_platform=dict(
        last_completed_node_id="final", last_completed_round_index=len(stages)))
    db = MagicMock()
    db.__enter__.return_value.execute.return_value = [
        {"payload_json": json.dumps(dict(round_id=str(i), fit_statistics={"galfits_stage":stage}))}
        for i,stage in enumerate(stages)]
    result = {"business_state":"completed"}
    with patch.object(main, "_connect", return_value=db):
        main._check_galfits_stages("task", request, result)
    assert (result["business_state"] == "completed") == success
    if success:
        assert result["final_archive"] == str(len(stages)-1)


@pytest.mark.parametrize("band,stem", [("single_band","workflow_galfit"), ("multi_band","workflow_galfits")])
@pytest.mark.parametrize("mode", ["standard", "expert"])
def test_mode_prompt_matrix(monkeypatch, tmp_path, band, stem, mode):
    monkeypatch.setattr(main.SETTINGS, "workflow_file", tmp_path / "workflow_galfit.md")
    monkeypatch.setattr(main.SETTINGS, "workflow_galfits_file", tmp_path / "workflow_galfits.md")
    request = dict(data_type=band, workflow_mode=mode, fit_type="ai", expert_components="disk(sersic)",
                   fitting_mode="All Stages", max_rounds=8, galaxy_dir="/tmp/test", instructions="inspect center",
                   options=[], feedme="input.feedme", lyric_file="input.lyric")
    filename = stem + ("_s1" if mode == "expert" else "") + ".md"
    assert main._workflow_file_for_request(request) == tmp_path / filename
    if mode == "expert":
        with pytest.raises(ValueError, match="专家工作流"):
            main._build_ai_prompt("test", request)
        (tmp_path / filename).write_text("input={argument} constraint={expert_components}")
    prompt = main._build_ai_prompt("test", request)
    assert filename in prompt and "inspect center" in prompt
    assert ("disk(sersic)" in prompt) == (mode == "expert")
    if mode == "expert":
        assert "input=" + (request["feedme"] if band == "single_band" else request["lyric_file"]) in prompt
        assert "{expert_components}" not in prompt
    assert ("run_galfits_image_sed_fitting" in prompt) == (band == "multi_band")
